from abc import ABC
from abc import abstractmethod
from copy import deepcopy
from pathlib import Path

from clive.constants import TOOL_EXPECT_FIELD
from clive.tool_expectation import valid_expectation
from clive.tools.tool import ToolDefinition


class ToolEntry:
    def __init__(
        self, definition, tool, *, result_filter=None, read_only=False
    ):
        self.definition = definition
        self.tool = tool
        self.result_filter = result_filter
        self.read_only = read_only

    @property
    def name(self):
        return self.definition["name"]

    def validate_input(self, inputs):
        schema = (
            self
            .definition["parameters"]
            .get("properties", {})
            .get(TOOL_EXPECT_FIELD)
        )
        if not valid_expectation(inputs.expectation, schema):
            raise ValueError(self.tool.expectation_error)
        inputs.validate_key()

    def bind(self, fields, inputs):
        if (
            inputs.output_filter is not None
            and not self.tool.result_filter_allowed
        ):
            message = "this tool does not accept result filters"
            raise ValueError(message)
        operation = self.tool.from_dict(fields, inputs)
        if self.read_only and not operation.read_only_safe:
            message = "tool denied by read_only access"
            raise ValueError(message)
        return operation


class ToolSource(ABC):
    @abstractmethod
    def snapshot(self):
        raise NotImplementedError

    @abstractmethod
    def entries(self):
        raise NotImplementedError

    @abstractmethod
    def find_entry(self, name):
        raise NotImplementedError

    def responses_tools(self):
        return [entry.definition for entry in self.entries()]

    def find_tool(self, name):
        entry = self.find_entry(name)
        return None if entry is None else entry.tool


class StaticToolClient(ToolSource):
    # A client whose tool set is fixed when it is built. It is its own
    # snapshot and owns no connections that need readiness or cleanup.
    def __init__(self, entries, directory=None, *, advertised_only=()):
        self.directory = (
            Path.cwd() if directory is None else Path(directory).absolute()
        )
        self._entries = {}
        for entry in entries:
            if entry.name in self._entries:
                message = f"duplicate tool names: {entry.name!r}"
                raise ValueError(message)
            self._entries[entry.name] = entry
        self._advertised_only = {}
        for definition in advertised_only:
            name = definition["name"]
            if name in self._entries or name in self._advertised_only:
                message = f"duplicate tool names: {name!r}"
                raise ValueError(message)
            self._advertised_only[name] = definition
        self._definitions = (
            *(entry.definition for entry in self._entries.values()),
            *self._advertised_only.values(),
        )

    def entries(self):
        return self._entries.values()

    def find_entry(self, name):
        return self._entries.get(name)

    def advertised_only_definition(self, name):
        return self._advertised_only.get(name)

    def responses_tools(self):
        return self._definitions

    def snapshot(self):
        return self

    def mcp_health_targets(self):
        return ()

    def wait_until_ready(self, timeout):
        del timeout

    def close(self):
        pass


class ToolCatalog(StaticToolClient):
    def __init__(self, tools, directory=None):
        tools = tuple(tools)
        for tool in tools:
            if not isinstance(tool, ToolDefinition):
                message = "catalog entries must be ToolDefinition objects"
                raise TypeError(message)
        super().__init__(
            (
                ToolEntry(deepcopy(tool.responses_definition()), tool)
                for tool in tools
            ),
            directory,
        )


class RefreshingToolClient(ToolSource):
    def entries(self):
        return self.snapshot().entries()

    def find_entry(self, name):
        return self.snapshot().find_entry(name)

    def responses_tools(self):
        return self.snapshot().responses_tools()

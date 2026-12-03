import json

import pytest

from clive.session.multicall import parallel_definition
from clive.tools.arguments import offered_tool_definition
from clive.tools.arguments import split_tool_input
from clive.tools.catalog import StaticToolClient
from clive.tools.catalog import ToolCatalog
from clive.tools.catalog import ToolEntry
from clive.tools.result import ToolResult
from clive.tools.tool import AICallableTool


class ExampleTool(AICallableTool):
    def __init__(self, name):
        super().__init__(name, f"{name} description", {"type": "object"})

    def from_dict(self, fields, inputs):
        return ExampleTool(self.name)

    def execute(self, cancel=None, output_path=None):
        return ToolResult("")


def test_catalog_preserves_order_and_resolves_by_name():
    first = ExampleTool("first")
    second = ExampleTool("second")
    catalog = ToolCatalog((first, second))

    first_entry, second_entry = catalog.entries()
    assert first_entry.tool is first
    assert second_entry.tool is second
    assert catalog.find_entry("first") is first_entry
    assert catalog.find_entry("second") is second_entry
    assert catalog.find_entry("missing") is None


def test_catalog_rejects_duplicate_names():
    with pytest.raises(ValueError, match="duplicate tool names: 'same'"):
        ToolCatalog((ExampleTool("same"), ExampleTool("same")))


def test_catalog_rejects_non_tools():
    with pytest.raises(TypeError, match="ToolDefinition"):
        ToolCatalog((object(),))


def test_catalog_builds_protocol_definitions():
    tool = ExampleTool("example")
    catalog = ToolCatalog((tool,))

    assert catalog.responses_tools() == (tool.responses_definition(),)


def test_catalog_advertises_parallel_without_an_executable_entry():
    tool = ExampleTool("example")
    entry = ToolEntry(tool.responses_definition(), tool)
    parallel = parallel_definition()
    catalog = StaticToolClient((entry,), advertised_only=(parallel,))

    assert catalog.responses_tools() == (entry.definition, parallel)
    assert catalog.find_entry(tool.name) is entry
    assert catalog.find_entry(parallel["name"]) is None
    assert catalog.advertised_only_definition(parallel["name"]) is parallel


def test_tool_entry_validates_offered_expectation(tmp_path):
    tool = ExampleTool("example")
    definition = offered_tool_definition(tool.responses_definition())
    expectation = definition["parameters"]["properties"]["expect"]
    expectation["required"] = ["expected_time"]
    entry = ToolEntry(definition, tool)
    for invalid in ({"expected_bytes": 20}, {"expected_time": float("nan")}):
        _, inputs = split_tool_input(tmp_path, expect=invalid)
        with pytest.raises(ValueError, match="expect is required"):
            entry.validate_input(inputs)
    fields, inputs = split_tool_input(tmp_path, expect={"expected_time": 5})
    entry.validate_input(inputs)
    assert entry.bind(fields, inputs).name == tool.name


def test_read_only_entry_rejects_unsafe_bound_operation(tmp_path):
    tool = ExampleTool("example")
    entry = ToolEntry(tool.responses_definition(), tool, read_only=True)
    with pytest.raises(ValueError, match="denied by read_only access"):
        entry.bind(*split_tool_input(tmp_path))


def test_tool_result_projects_current_structured_outcome():
    result = ToolResult.from_details({"status": "ok"})
    updated = result._replace(details={"status": "updated"})
    assert json.loads(updated.text) == {"status": "updated"}
    assert updated._replace(text_override="explicit text").text == (
        "explicit text"
    )

import json
from copy import deepcopy
from pathlib import Path

from clive.constants import JSON_QUERY_FILTER_FIELD
from clive.constants import RIPGREP_FILTER_FIELD
from clive.constants import TOOL_EXPECT_FIELD
from clive.constants import TOOL_KEY_FIELD


def add_invocation_fields(schema, *, requires_key):
    properties = schema.setdefault("properties", {})
    properties.setdefault(
        "cwd",
        {
            "type": "string",
            "minLength": 1,
            "description": "Per-call working directory override.",
        },
    )
    if requires_key and TOOL_KEY_FIELD not in properties:
        properties[TOOL_KEY_FIELD] = {
            "type": "string",
            "minLength": 1,
            "description": "Human-readable operation key.",
        }
        _require_field(schema, TOOL_KEY_FIELD)
    return properties


def offered_tool_definition(
    definition, *, result_filters=False, requires_key=True
):
    definition = deepcopy(definition)
    schema = definition.setdefault("parameters", {"type": "object"})
    if not isinstance(schema, dict):
        return definition
    properties = add_invocation_fields(schema, requires_key=requires_key)
    if TOOL_EXPECT_FIELD not in properties:
        from clive.tool_expectation import expectation_schema

        properties[TOOL_EXPECT_FIELD] = expectation_schema()
        _require_field(schema, TOOL_EXPECT_FIELD)
    if result_filters:
        properties[RIPGREP_FILTER_FIELD] = {
            "type": "string",
            "minLength": 1,
            "description": (
                "Pipe this tool's complete result through ripgrep. Mutually "
                "exclusive with json_query_filter."
            ),
        }
        properties[JSON_QUERY_FILTER_FIELD] = {
            "type": "string",
            "minLength": 1,
            "description": (
                "Pipe this tool's complete result through a jq-compatible "
                "query. Mutually exclusive with ripgrep_filter."
            ),
        }
    return definition


def _require_field(schema, field):
    required = schema.setdefault("required", [])
    if field not in required:
        required.append(field)


def decode_tool_arguments(text):
    arguments = json.loads(text)
    if not isinstance(arguments, dict):
        message = "arguments must be a JSON object"
        raise ValueError(message)
    return arguments


_MISSING_KEY = object()
_NO_FILTER = object()


class ToolInputError(ValueError):
    def __init__(self, result):
        super().__init__(result.failure_summary or result.text)
        self.result = result


def split_tool_input(
    directory,
    read_baselines=None,
    capture_guard=None,
    /,
    *,
    expect=None,
    background=False,
    key=_MISSING_KEY,
    cwd=".",
    ripgrep_filter=_NO_FILTER,
    json_query_filter=_NO_FILTER,
    **fields,
):
    if not isinstance(cwd, str) or not cwd:
        message = "cwd must be a non-empty string"
        raise ValueError(message)
    return fields, ToolOptions(
        str(Path(directory) / cwd),
        key,
        expect,
        background is True,
        _output_filter(ripgrep_filter, json_query_filter),
        read_baselines=read_baselines,
        capture_guard=capture_guard,
    )


class ToolOptions:
    def __init__(
        self,
        cwd,
        key,
        expectation,
        background,
        output_filter,
        *,
        read_baselines,
        capture_guard,
    ):
        self.cwd = cwd
        self._key = key
        self.expectation = expectation
        self.background = background
        self.output_filter = output_filter
        self._read_baselines = read_baselines
        self._capture_guard = capture_guard

    def read_context(self):
        if self.background or self.output_filter is not None:
            return None
        if self._read_baselines is None:
            return None
        return self._read_baselines()

    def instruction_guard(self):
        if self._capture_guard is not None:
            return self._capture_guard()
        return None

    @property
    def key(self):
        return None if self._key is _MISSING_KEY else self._key

    def validate_key(self):
        if self._key is _MISSING_KEY:
            return
        match self._key:
            case str() if self._key:
                return
        message = "key must be a non-empty string"
        raise ValueError(message)


def _output_filter(ripgrep_filter, json_query_filter):
    if ripgrep_filter is _NO_FILTER:
        if json_query_filter is _NO_FILTER:
            return None
        name, value = JSON_QUERY_FILTER_FIELD, json_query_filter
    elif json_query_filter is _NO_FILTER:
        name, value = RIPGREP_FILTER_FIELD, ripgrep_filter
    else:
        message = "only one tool result filter may be provided"
        raise ValueError(message)
    match value:
        case str() if value:
            return name, value
        case _:
            message = f"{name} must be a non-empty string"
            raise ValueError(message)

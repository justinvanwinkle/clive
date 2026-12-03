import json
from copy import deepcopy
from pathlib import Path
from typing import NamedTuple

from clive.constants import LSP_TOOL_OPERATIONS
from clive.lsp_documents import code_units
from clive.lsp_documents import supports_capability
from clive.tool_expectation import expectation_schema
from clive.tools.failure import schema_problems
from clive.tools.result import ToolResult
from clive.tools.tool import AICallableTool
from clive.tools.tool import path_instruction_directories
from clive.tools.tool import resolve_cwd

_POSITION_KINDS = frozenset({
    "position",
    "references",
    "completion",
    "rename",
    "on_type_formatting",
})
_RANGE_KINDS = frozenset({
    "range",
    "actions",
    "range_formatting",
    "color_range",
})
_FORMATTING_KINDS = frozenset({
    "formatting",
    "range_formatting",
    "on_type_formatting",
})

# Marks a field that is accepted but neither required nor shown in examples.
_OPTIONAL = object()
_POSITIVE = {"type": "integer", "minimum": 1}
_NAME = {"type": "string", "minLength": 1}
_TRIGGER = {"type": "string", "minLength": 1, "maxLength": 1}
_OBJECTS = {"type": "array", "items": {"type": "object"}}
_STRINGS = {"type": "array", "items": {"type": "string"}}
_SOURCE_SERVER = ("server", _NAME, "SOURCE_SERVER")
_POSITION_FIELDS = (("line", _POSITIVE, 1), ("character", _POSITIVE, 1))
_RANGE_FIELDS = tuple(
    (name, _POSITIVE, 1)
    for name in ("start_line", "start_character", "end_line", "end_character")
)
_FORMATTING_FIELDS = (
    ("tab_size", _POSITIVE, 4),
    ("insert_spaces", {"type": "boolean"}, True),
)
_ITEM_FIELDS = (
    _SOURCE_SERVER,
    ("item", {"type": "object"}, {"data": "RETURNED_ITEM"}),
)
_POINT = {
    "type": "object",
    "properties": {"line": _POSITIVE, "character": _POSITIVE},
    "required": ["line", "character"],
    "additionalProperties": False,
}
_RESULT_ID = {
    "type": "object",
    "properties": {"uri": _NAME, "value": _NAME},
    "required": ["uri", "value"],
    "additionalProperties": False,
}
_COLOR = {
    "type": "object",
    "properties": {
        key: {"type": "number", "minimum": 0, "maximum": 1}
        for key in ("red", "green", "blue", "alpha")
    },
    "required": ["red", "green", "blue", "alpha"],
    "additionalProperties": False,
}
# The input fields after "path" for each tool kind, in schema order, as
# (name, schema, example value or _OPTIONAL).
_KIND_FIELDS = {
    "position": _POSITION_FIELDS,
    "references": (
        *_POSITION_FIELDS,
        (
            "include_declaration",
            {"type": "boolean", "default": True},
            _OPTIONAL,
        ),
    ),
    "completion": (
        *_POSITION_FIELDS,
        ("trigger_character", _TRIGGER, _OPTIONAL),
    ),
    "rename": (*_POSITION_FIELDS, ("new_name", _NAME, "renamed_symbol")),
    "on_type_formatting": (
        *_POSITION_FIELDS,
        ("trigger_character", _TRIGGER, ";"),
        *_FORMATTING_FIELDS,
    ),
    "range": _RANGE_FIELDS,
    "actions": (
        *_RANGE_FIELDS,
        ("diagnostics", _OBJECTS, _OPTIONAL),
        ("only", _STRINGS, _OPTIONAL),
    ),
    "range_formatting": (*_RANGE_FIELDS, *_FORMATTING_FIELDS),
    "color_range": (
        *_RANGE_FIELDS,
        ("color", _COLOR, {"red": 1, "green": 0, "blue": 0, "alpha": 1}),
    ),
    "formatting": _FORMATTING_FIELDS,
    "query": (("query", {"type": "string"}, "Symbol"),),
    "item": _ITEM_FIELDS,
    "hierarchy_item": _ITEM_FIELDS,
    "positions": (
        (
            "positions",
            {"type": "array", "minItems": 1, "items": _POINT},
            [{"line": 1, "character": 1}],
        ),
    ),
    "token_delta": (
        _SOURCE_SERVER,
        ("previous_result_id", _NAME, "PRIOR_RESULT_ID"),
    ),
    "workspace_diagnostics": (
        _SOURCE_SERVER,
        ("previous_result_ids", {"type": "array", "items": _RESULT_ID}, []),
    ),
}


class EditCandidate(NamedTuple):
    selector: str
    title: str
    edit: dict | list


class ProposalIssue(NamedTuple):
    selector: str
    title: str
    reason: str

    def as_document(self):
        return {
            "selector": self.selector,
            "title": self.title,
            "proposal_error": self.reason,
        }


def create_lsp_tools(root, endpoints, *, proposals, workspace_modes):
    endpoints = sorted_endpoints(endpoints)
    identities = set()
    for _mode, record in endpoints:
        if record["position_encoding"] not in {"utf-8", "utf-16", "utf-32"}:
            message = "LSP startup reported an unknown position encoding"
            raise ValueError(message)
        for extension in record["extensions"]:
            identity = record["server"], extension
            if identity in identities:
                message = f"duplicate LSP server/file-type identity: {identity}"
                raise ValueError(message)
            identities.add(identity)
    tools = []
    for name, method, capability, kind, description in LSP_TOOL_OPERATIONS:
        available = tuple(
            record
            for _mode, record in endpoints
            if supports_capability(record["capabilities"], capability)
        )
        if available:
            tools.append(
                LspTool(
                    root,
                    name,
                    method,
                    kind,
                    description,
                    available,
                    proposals=proposals,
                    workspace_modes=workspace_modes,
                )
            )
    return tuple(sorted(tools, key=lambda tool: tool.name))


def sorted_endpoints(endpoints):
    return tuple(
        sorted(
            ((mode, deepcopy(record)) for mode, record in endpoints),
            key=lambda endpoint: (
                endpoint[1]["server"],
                tuple(sorted(endpoint[1]["extensions"])),
            ),
        )
    )


def file_endpoints(root, path, advertised, workspace_modes):
    suffix = path.suffix.lower()
    identities = {
        (record["server"], tuple(record["extensions"]))
        for record in advertised
        if suffix in record["extensions"]
    }
    return sorted_endpoints(
        (mode, record)
        for mode, record in workspace_modes.endpoints(root)
        if (record["server"], tuple(record["extensions"])) in identities
    )


def validate_tool_fields(schema, arguments):
    # The invocation envelope is validated before binding a tool.
    envelope = {"key", "expect"}
    fields = {
        key: value for key, value in arguments.items() if key not in envelope
    }
    required = [key for key in schema["required"] if key not in envelope]
    field_schema = {**schema, "required": required}
    if problems := schema_problems(fields, field_schema):
        problem = problems[0]
        message = f"{problem['path']}: {problem['message']}"
        raise ValueError(message)


def existing_path(root, value):
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = root / path
    path = path.resolve()
    if not path.is_file():
        msg = f"path must name an existing file: {path}"
        raise ValueError(msg)
    return path


class LspTool(AICallableTool):
    def __init__(
        self,
        root,
        name,
        method,
        kind,
        description,
        advertised,
        *,
        proposals,
        workspace_modes,
        path=None,
        server=None,
        parameters=None,
        cwd=None,
    ):
        self._root = Path(root).resolve()
        self._method = method
        self._kind = kind
        self._advertised = advertised
        self._proposals = proposals
        self._workspace_modes = workspace_modes
        self._tool_name = name
        self._tool_description = description
        self._path = path
        self._server = server
        self._parameters = parameters
        self._cwd = cwd
        self._proposal_kind = _PROPOSAL_KINDS.get(method)
        extension_set = set()
        for record in advertised:
            extension_set.update(record["extensions"])
        extensions = sorted(extension_set)
        schema, example = _input_schema(kind, extensions[0])
        example.update(key="lsp-query", expect={"expected_bytes": 20000})
        description += (
            f" Available file types: {', '.join(extensions)}. "
            "Path selects the language server; it must name an existing file. "
            "Input lines and characters are 1-based Unicode code points; "
            "range ends are exclusive. Results preserve native LSP data: "
            "URIs and zero-based positions in each result's position_encoding. "
            "Results are grouped by source server. Keep server and complete "
            "item (including opaque data) for resolve/hierarchy calls. "
            "Reuse the result's cwd for resolve, hierarchy, and token-delta "
            "calls; opaque state belongs to that workspace's server. "
            "This tool writes no files and executes no returned commands. "
            f"Example: {json.dumps(example, separators=(',', ':'))}."
        )
        if self._proposal_kind is not None:
            description += (
                " Applicable edits include saved proposal IDs and previews. "
                "Apply a chosen proposal through fs with "
                '{"ops":[{"key":"apply-edit","op":"apply_lsp_edit",'
                '"proposal_id":"RETURNED_ID"}],'
                '"expect":{"expected_bytes":20000}}. '
                "Do not translate LSP ranges into patches yourself. "
                "Alternatives have separate IDs; proposal_errors explain "
                "edits that could not be captured safely."
            )
        super().__init__(f"lsp_{name}", description, schema)

    def instruction_directories(self):
        return path_instruction_directories(self._cwd, self._path)

    def from_dict(self, fields, inputs):
        validate_tool_fields(self.input_schema, fields)
        parameters = {
            key: fields[key]
            for key, _schema, _example in _KIND_FIELDS.get(self._kind, ())
            if key != "server" and key in fields
        }
        return LspTool(
            self._root,
            self._tool_name,
            self._method,
            self._kind,
            self._tool_description,
            self._advertised,
            proposals=self._proposals,
            workspace_modes=self._workspace_modes,
            path=fields["path"],
            server=fields.get("server"),
            parameters=LspParameters(parameters),
            cwd=inputs.cwd,
        )

    def execute(self, cancel, output_path=None):
        assert self._parameters is not None
        try:
            path, endpoints, directory = self._select_endpoints()
            source_text = path.read_bytes().decode("utf-8")
            text = source_text.replace("\r\n", "\n").replace("\r", "\n")
            prepared = [
                (
                    mode,
                    record,
                    self._parameters.encode(
                        self._kind, path, text, record["position_encoding"]
                    ),
                )
                for mode, record in endpoints
            ]
        except (OSError, TypeError, ValueError) as error:
            return ToolResult.error(str(error))
        results = []
        failed = False
        diagnosed_modes = []
        for mode, record, parameters in prepared:
            if cancel.is_cancelled:
                return ToolResult.from_details(
                    {
                        "cwd": str(directory),
                        "results": results,
                        "error": "LSP request interrupted",
                    },
                    failed=True,
                )
            result = {
                "server": record["server"],
                "position_encoding": record["position_encoding"],
            }
            try:
                if not self._method:
                    if any(previous is mode for previous in diagnosed_modes):
                        continue
                    diagnosed_modes.append(mode)
                    result.pop("server")
                    result["servers"] = sorted({
                        source["server"]
                        for candidate, source in endpoints
                        if candidate is mode
                    })
                    result["result"] = mode.diagnostics(path, cancel=cancel)
                elif self._proposal_kind:
                    native, documents = mode.request_lsp_with_documents(
                        record["server"],
                        self._method,
                        parameters,
                        path=path,
                        source_text=source_text,
                        cancel=cancel,
                    )
                    result["result"] = native
                    result.update(
                        self._capture_proposals(native, path, record, documents)
                    )
                else:
                    result["result"] = mode.request_lsp(
                        record["server"],
                        self._method,
                        parameters,
                        path=path,
                        source_text=source_text,
                        cancel=cancel,
                    )
                if self._method.startswith("textDocument/semanticTokens/"):
                    result["legend"] = record["capabilities"][
                        "semanticTokensProvider"
                    ].get("legend", {})
            except Exception as error:
                result["error"] = str(error)
                failed = True
            results.append(result)
        payload = {"cwd": str(directory), "results": results}
        if failed:
            payload["error"] = "one or more language-server requests failed"
        return ToolResult.from_details(deepcopy(payload), failed=failed)

    def _capture_proposals(self, native, path, record, documents):
        assert self._proposals is not None
        proposals = []
        errors = []
        try:
            candidates = list(_edit_candidates(self._proposal_kind, native))
        except (KeyError, TypeError, ValueError) as error:
            return {
                "proposal_errors": [
                    {"selector": "", "proposal_error": str(error)}
                ]
            }
        for candidate in candidates:
            if isinstance(candidate, ProposalIssue):
                errors.append(candidate.as_document())
                continue
            try:
                proposal = self._proposals.capture(
                    deepcopy(candidate.edit),
                    source_path=path,
                    server=record["server"],
                    position_encoding=record["position_encoding"],
                    documents=documents,
                )
            except (
                AttributeError,
                LookupError,
                OSError,
                TypeError,
                ValueError,
            ) as error:
                issue = ProposalIssue(
                    candidate.selector, candidate.title, str(error)
                )
                errors.append(issue.as_document())
            else:
                if proposal["files"]:
                    proposals.append({
                        "selector": candidate.selector,
                        "title": candidate.title,
                        **proposal,
                    })
        return {
            **({"proposals": proposals} if proposals else {}),
            **({"proposal_errors": errors} if errors else {}),
        }

    def _select_endpoints(self):
        root = resolve_cwd(self._root, self._cwd)
        path = existing_path(root, self._path)
        endpoints = file_endpoints(
            root, path, self._advertised, self._workspace_modes
        )
        if self._server is not None:
            endpoints = [
                item for item in endpoints if item[1]["server"] == self._server
            ]
        if not endpoints:
            msg = (
                "invalid operation/file-type/server combination; "
                "use an advertised file type and source server"
            )
            raise ValueError(msg)
        if (
            self._kind
            in {
                "item",
                "hierarchy_item",
                "token_delta",
                "workspace_diagnostics",
            }
            and len(endpoints) != 1
        ):
            msg = "source server does not uniquely identify an endpoint"
            raise ValueError(msg)
        return path, endpoints, root


_PROPOSAL_KINDS = {
    "textDocument/rename": "workspace",
    "textDocument/formatting": "text_edits",
    "textDocument/rangeFormatting": "text_edits",
    "textDocument/onTypeFormatting": "text_edits",
    "textDocument/codeAction": "actions",
    "codeAction/resolve": "action",
    "textDocument/completion": "completions",
    "completionItem/resolve": "completion",
    "textDocument/inlayHint": "hints",
    "inlayHint/resolve": "hint",
    "textDocument/colorPresentation": "colors",
}


def _edit_candidates(kind, value):
    if value is None:
        return
    if kind in {"workspace", "text_edits"}:
        expected_type = dict if kind == "workspace" else list
        if not isinstance(value, expected_type):
            message = f"invalid LSP {kind} result"
            raise TypeError(message)
        if _has_edits(value):
            yield EditCandidate("", "", value)
        return
    defaults = {}
    if kind in {"action", "completion", "hint"}:
        items = [("", value)]
    elif kind == "completions" and isinstance(value, dict):
        entries = value["items"]
        if not isinstance(entries, list):
            message = "completion result items must be an array"
            raise TypeError(message)
        items = [
            (f"/items/{index}", item) for index, item in enumerate(entries)
        ]
        defaults = value.get("itemDefaults", {})
        if not isinstance(defaults, dict):
            message = "completion itemDefaults must be an object"
            raise TypeError(message)
    elif isinstance(value, list):
        items = [(f"/{index}", item) for index, item in enumerate(value)]
    else:
        return
    for selector, item in items:
        if not isinstance(item, dict):
            continue
        if kind in {"actions", "action"}:
            if _has_edits(item.get("edit")):
                edit_selector = f"{selector}/edit"
                title = _item_title(item, "title", "Code action")
                if item.get("disabled") is not None:
                    yield ProposalIssue(
                        edit_selector, title, "code action is disabled"
                    )
                else:
                    yield EditCandidate(edit_selector, title, item["edit"])
        elif kind in {"hints", "hint"}:
            if item.get("textEdits"):
                yield EditCandidate(
                    f"{selector}/textEdits", "Inlay hint", item["textEdits"]
                )
        else:
            yield from _item_edit_candidates(
                selector, item, defaults, completion=kind != "colors"
            )


def _has_edits(value):
    if isinstance(value, dict) and set(value) <= {
        "changes",
        "documentChanges",
        "changeAnnotations",
    }:
        changes = value.get("changes", {})
        documents = value.get("documentChanges", [])
        if isinstance(changes, dict) and isinstance(documents, list):
            return bool(documents) or any(changes.values())
    return value is not None and value not in ([], {})


def _item_title(item, field, fallback):
    title = item.get(field, fallback)
    if not isinstance(title, str):
        message = f"LSP {field} must be a string"
        raise TypeError(message)
    return title


def _item_edit_candidates(selector, item, defaults, *, completion):
    primary = item.get("textEdit")
    additional = item.get("additionalTextEdits", [])
    if completion and primary is None and "editRange" in defaults:
        text = item.get(
            "textEditText", item.get("insertText", item.get("label"))
        )
        edit_range = defaults["editRange"]
        primary = {"newText": text}
        if isinstance(edit_range, dict) and "insert" in edit_range:
            primary.update(edit_range)
        else:
            primary["range"] = edit_range
    if primary is None and not additional:
        return
    title = _item_title(item, "label", "Text edit")
    if primary is None:
        yield ProposalIssue(
            selector, title, "item has no explicit primary text edit"
        )
        return
    if completion and (
        item.get("insertTextFormat", defaults.get("insertTextFormat")) == 2
        or item.get("insertTextMode", defaults.get("insertTextMode")) == 2
    ):
        yield ProposalIssue(
            selector, title, "completion needs snippet/indentation expansion"
        )
        return
    if not isinstance(additional, list):
        yield ProposalIssue(
            selector, title, "additionalTextEdits must be an array"
        )
        return
    if (
        isinstance(primary, dict)
        and "insert" in primary
        and "replace" in primary
    ):
        for choice in ("insert", "replace"):
            yield EditCandidate(
                f"{selector}/textEdit/{choice}",
                title,
                [
                    {
                        "range": primary[choice],
                        "newText": primary.get("newText"),
                    },
                    *additional,
                ],
            )
    else:
        yield EditCandidate(selector, title, [primary, *additional])


def _input_schema(kind, extension):
    properties = {"path": {"type": "string", "minLength": 1}}
    required = ["path"]
    example = {"path": f"src/example{extension}"}
    for name, schema, sample in _KIND_FIELDS.get(kind, ()):
        properties[name] = deepcopy(schema)
        if sample is not _OPTIONAL:
            required.append(name)
            example[name] = deepcopy(sample)
    properties["expect"] = expectation_schema()
    required.append("expect")
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }, example


class LspParameters:
    def __init__(self, fields):
        self._fields = fields

    def encode(self, kind, path, text, encoding):
        fields = self._fields
        if kind == "item":
            return fields["item"]
        if kind == "hierarchy_item":
            return {"item": fields["item"]}
        if kind == "query":
            return {"query": fields["query"]}
        if kind == "workspace_diagnostics":
            return {"previousResultIds": fields["previous_result_ids"]}
        params = {"textDocument": {"uri": path.as_uri()}}
        if kind in _POSITION_KINDS:
            params["position"] = _position(
                text, fields["line"], fields["character"], encoding
            )
        if kind in _RANGE_KINDS:
            start = (fields["start_line"], fields["start_character"])
            end = (fields["end_line"], fields["end_character"])
            if end < start:
                msg = "range end precedes its start"
                raise ValueError(msg)
            params["range"] = {
                "start": _position(text, *start, encoding),
                "end": _position(text, *end, encoding),
            }
        if kind == "references":
            params["context"] = {
                "includeDeclaration": fields.get("include_declaration", True)
            }
        elif kind == "completion":
            trigger = fields.get("trigger_character")
            if trigger is None:
                params["context"] = {"triggerKind": 1}
            else:
                params["context"] = {
                    "triggerKind": 2,
                    "triggerCharacter": trigger,
                }
        elif kind == "rename":
            params["newName"] = fields["new_name"]
        elif kind == "positions":
            params["positions"] = [
                _position(text, point["line"], point["character"], encoding)
                for point in fields["positions"]
            ]
        elif kind == "actions":
            params["context"] = {
                "diagnostics": list(fields.get("diagnostics", ())),
                "triggerKind": 1,
            }
            if "only" in fields:
                params["context"]["only"] = fields["only"]
        if kind == "on_type_formatting":
            params["ch"] = fields["trigger_character"]
        if kind == "token_delta":
            params["previousResultId"] = fields["previous_result_id"]
        if kind in _FORMATTING_KINDS:
            params["options"] = {
                "tabSize": fields["tab_size"],
                "insertSpaces": fields["insert_spaces"],
            }
        if kind == "color_range":
            params["color"] = dict(fields["color"])
        return params


def _position(text, line, character, encoding):
    lines = text.split("\n")
    if line > len(lines):
        msg = "line is outside the document"
        raise ValueError(msg)
    content = lines[line - 1]
    if character > len(content) + 1:
        msg = "character is outside the document line"
        raise ValueError(msg)
    offset = code_units(content[: character - 1], encoding)
    return {"line": line - 1, "character": offset}

import json
from copy import deepcopy
from pathlib import Path

from clive.constants import LSP_RENAME_SYMBOL_TOOL_NAME
from clive.lsp_documents import read_position
from clive.lsp_documents import supports_capability
from clive.mode_router import ModeError
from clive.tool_expectation import expectation_schema
from clive.tools.lsp import existing_path
from clive.tools.lsp import file_endpoints
from clive.tools.lsp import sorted_endpoints
from clive.tools.lsp import validate_tool_fields
from clive.tools.result import ToolResult
from clive.tools.tool import AICallableTool
from clive.tools.tool import path_instruction_directories
from clive.tools.tool import resolve_cwd


def create_lsp_rename_tools(
    root, endpoints, *, proposals, applier, workspace_modes
):
    candidates = []
    for mode, record in endpoints:
        capabilities = record["capabilities"]
        if not supports_capability(capabilities, "documentSymbolProvider"):
            continue
        if supports_capability(capabilities, "renameProvider"):
            candidates.append((mode, record))
    available = tuple(record for _mode, record in sorted_endpoints(candidates))
    if not available:
        return ()
    return (
        LspRenameSymbolTool(
            root, available, proposals, applier, workspace_modes=workspace_modes
        ),
    )


def _status(status, *, is_error=False, **fields):
    document = {"status": status, **fields}
    return ToolResult.from_details(document, failed=is_error)


def _error(reason):
    return _status("error", is_error=True, reason=reason)


def _split_symbol(value):
    segments = value.split(".")
    if any(segment == "" for segment in segments):
        message = f"invalid symbol: {value!r}"
        raise ValueError(message)
    return segments


def _resolve(symbols, segments):
    unique = {}
    fallback = {}
    target = tuple(segments)
    for qualified, position in _iter_symbols(symbols):
        label = ".".join(qualified)
        if qualified[-len(target) :] == target:
            unique.setdefault(label, position)
        if qualified[-1] == target[-1]:
            fallback[label] = None
    return list(unique.items()), list(fallback)


def _iter_symbols(symbols, parents=()):
    for item in symbols:
        name = item["name"]
        if "selectionRange" in item:
            qualified = (*parents, name)
            position = read_position(item["selectionRange"]["start"])
            yield qualified, position
            yield from _iter_symbols(item.get("children", []), qualified)
            continue
        container = item.get("containerName", "")
        parts = container.split(".") if container != "" else ()
        if "" in parts:
            message = "invalid container name"
            raise TypeError(message)
        position = read_position(item["location"]["range"]["start"])
        yield (*parts, name), position


class LspRenameSymbolTool(AICallableTool):
    def __init__(
        self,
        root,
        advertised,
        proposals,
        applier,
        *,
        workspace_modes,
        path=None,
        segments=(),
        new_name=None,
        server=None,
        cwd=None,
        key=None,
    ):
        self._root = Path(root).resolve()
        self._advertised = advertised
        self._proposals = proposals
        self._applier = applier
        self._workspace_modes = workspace_modes
        self._path = path
        self._segments = segments
        self._new_name = new_name
        self._server = server
        self._cwd = cwd
        self._key = key
        extension_set = set()
        for record in advertised:
            extension_set.update(record["extensions"])
        extensions = sorted(extension_set)
        schema = {
            "type": "object",
            "properties": {
                "path": {"type": "string", "minLength": 1},
                "symbol": {"type": "string", "minLength": 1},
                "new_name": {"type": "string", "minLength": 1},
                "server": {"type": "string", "minLength": 1},
                "expect": expectation_schema(),
            },
            "required": ["path", "symbol", "new_name", "expect"],
            "additionalProperties": False,
        }
        example = {
            "path": f"src/example{extensions[0]}",
            "symbol": "ClassName.method_name",
            "new_name": "renamed_symbol",
            "key": "rename-symbol",
            "expect": {"expected_bytes": 20000},
        }
        description = (
            "Rename the symbol with the given name using the "
            "language server and apply the edit. "
            "Symbols are addressed by name or dotted container "
            "path; a bare name resolves when it is unique in "
            "the file. Ambiguous or unknown names apply nothing "
            "and return qualified candidates. "
            "The result reports one status: applied, ambiguous, "
            "no_match, or error. An applied result carries the "
            "diff, diagnostics, proposal ID, and the operation "
            "key that fs undo names. "
            f"Available file types: {', '.join(extensions)}. "
            "Path selects the language server; it must name an "
            "existing file. When several servers serve the file "
            "type, pass server. "
            f"Example: {json.dumps(example, separators=(',', ':'))}."
        )
        super().__init__(LSP_RENAME_SYMBOL_TOOL_NAME, description, schema)

    def instruction_directories(self):
        return path_instruction_directories(self._cwd, self._path)

    def from_dict(self, fields, inputs):
        validate_tool_fields(self.input_schema, fields)
        if inputs.key is None:
            message = "operation needs a string key"
            raise ValueError(message)
        return LspRenameSymbolTool(
            self._root,
            self._advertised,
            self._proposals,
            self._applier,
            workspace_modes=self._workspace_modes,
            path=fields["path"],
            segments=_split_symbol(fields["symbol"]),
            new_name=fields["new_name"],
            server=fields.get("server"),
            cwd=inputs.cwd,
            key=inputs.key,
        )

    def execute(self, cancel, output_path=None):
        key = self._key
        segments = self._segments
        try:
            path, endpoints, directory = self._select_endpoints()
        except (TypeError, ValueError) as error:
            return ToolResult.error(str(error))
        if self._applier.has_operation_key(key):
            return ToolResult.error(f"duplicate key: {key}")
        mode, record = endpoints[0]
        server = record["server"]
        uri = path.as_uri()
        try:
            source_text = path.read_bytes().decode("utf-8")
            symbols = mode.request_lsp(
                server,
                "textDocument/documentSymbol",
                {"textDocument": {"uri": uri}},
                path=path,
                source_text=source_text,
                cancel=cancel,
            )
        except Exception as error:
            return _error(f"could not read symbols: {error}")
        try:
            matches, fallback = _resolve(symbols, segments)
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            return _error(str(error))
        if not matches:
            return _status("no_match", candidates=fallback)
        if len(matches) > 1:
            candidates = [name for name, _position in matches]
            return _status("ambiguous", candidates=candidates)
        qualified, position = matches[0]
        if supports_capability(
            record["capabilities"], "renameProvider.prepareProvider"
        ):
            try:
                prepared = mode.request_lsp(
                    server,
                    "textDocument/prepareRename",
                    {
                        "textDocument": {"uri": uri},
                        "position": position.to_lsp(),
                    },
                    path=path,
                    source_text=source_text,
                    cancel=cancel,
                )
            except Exception as error:
                return _status(
                    "no_match", reason=f"rename refused: {error}", candidates=[]
                )
            if prepared is None:
                return _status(
                    "no_match",
                    reason="rename refused at this position",
                    candidates=[],
                )
        try:
            native, documents = mode.request_lsp_with_documents(
                server,
                "textDocument/rename",
                {
                    "textDocument": {"uri": uri},
                    "position": position.to_lsp(),
                    "newName": self._new_name,
                },
                path=path,
                source_text=source_text,
                cancel=cancel,
            )
        except Exception as error:
            return _error(f"rename failed: {error}")
        try:
            proposal = self._proposals.capture(
                deepcopy(native),
                source_path=path,
                server=server,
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
            return _error(str(error))
        if not proposal["files"]:
            return _error("rename produced no edits")
        try:
            applied = self._applier.apply_lsp_proposal(
                proposal["proposal_id"], key, cancel, cwd=str(directory)
            )
        except (OSError, TypeError, ValueError, ModeError) as error:
            return _error(str(error))
        if applied.get("status") not in {"applied", "partial"}:
            return _status(
                "error",
                is_error=True,
                reason=applied.get("reason", "rename edit was not applied"),
                proposal_id=proposal["proposal_id"],
            )
        return _status(
            "applied",
            cwd=str(directory),
            server=server,
            symbol=qualified,
            files=[item["path"] for item in applied.get("files", [])],
            diff=applied.get("diff", ""),
            diagnostics=applied.get("diagnostics", {}),
            proposal_id=proposal["proposal_id"],
            key=key,
            undoable=applied.get("undoable", False),
        )

    def _select_endpoints(self):
        root = resolve_cwd(self._root, self._cwd)
        path = existing_path(root, self._path)
        candidates = file_endpoints(
            root, path, self._advertised, self._workspace_modes
        )
        if not candidates:
            message = "invalid operation/file-type combination"
            raise ValueError(message)
        if self._server is None:
            if len(candidates) != 1:
                message = (
                    "several language servers serve this file type; pass server"
                )
                raise ValueError(message)
            return path, candidates, root
        server = self._server
        endpoints = [item for item in candidates if item[1]["server"] == server]
        if not endpoints:
            message = f"unknown language server: {server}"
            raise ValueError(message)
        if len(endpoints) > 1:
            message = "source server is ambiguous"
            raise ValueError(message)
        return path, endpoints, root

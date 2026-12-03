import json

import pytest

from clive.editing.lsp_proposals import LspEditProposals
from clive.tools.lsp import create_lsp_tools
from clive.workspace_modes import WorkspaceModes
from tests.tool_server import execute_tool


class LanguageMode:
    def __init__(self):
        self.requests = []
        self.records = []

    def declared_capabilities(self):
        return self.records

    def request_lsp_with_documents(self, *args, **options):
        return self.request_lsp(*args, **options), {}

    def request_lsp(
        self,
        server,
        method,
        params,
        *,
        path=None,
        source_text=None,
        cancel=None,
    ):
        self.requests.append((server, method, params, path, cancel))
        return {"answer": method}

    def diagnostics(self, path, *, cancel=None):
        self.requests.append(("diagnostics", path))
        return [{"message": "example diagnostic"}]


def endpoint(mode, server, extensions, capabilities, encoding="utf-16"):
    record = {
        "server": server,
        "extensions": extensions,
        "capabilities": capabilities,
        "position_encoding": encoding,
    }
    mode.records.append(record)
    return mode, record


def catalog_for(root, endpoints):
    registry = WorkspaceModes(
        root, lambda _: tuple(dict.fromkeys(mode for mode, _ in endpoints))
    )
    return create_lsp_tools(
        root,
        endpoints,
        proposals=LspEditProposals(root),
        workspace_modes=registry,
    )


def tools(root, *endpoints):
    return {tool.name: tool for tool in catalog_for(root, endpoints)}


def result(tool, arguments, cancel=None):
    response = execute_tool(tool, arguments, cancel, directory=tool._root)
    return response, response.details


def test_catalog_is_sorted_and_frozen_before_any_file_opens(tmp_path):
    mode = LanguageMode()
    caps = {"definitionProvider": {}, "hoverProvider": True}
    records = [endpoint(mode, "ty", [".pyi", ".py"], caps)]
    catalog = catalog_for(tmp_path, records)
    before = json.dumps([tool.responses_definition() for tool in catalog])
    names = [tool.name for tool in catalog]
    assert names == sorted(names)
    assert "lsp_goto_definition" in names
    assert "lsp_rename" not in names
    assert mode.requests == []
    caps["renameProvider"] = True
    (tmp_path / "other.ts").write_text("export const value = 1;\n")
    assert (
        json.dumps([tool.responses_definition() for tool in catalog]) == before
    )
    definition = next(
        tool for tool in catalog if tool.name.endswith("definition")
    )
    assert ".py, .pyi" in definition.description


def test_all_supported_filetypes_share_one_generic_tool(tmp_path):
    mode = LanguageMode()
    catalog = tools(
        tmp_path,
        endpoint(mode, "ty", [".py"], {"hoverProvider": True}),
        endpoint(mode, "ts", [".tsx", ".ts"], {"hoverProvider": {}}),
    )
    assert set(catalog) == {"lsp_diagnostics", "lsp_hover"}
    assert ".py, .ts, .tsx" in catalog["lsp_hover"].description


@pytest.mark.parametrize(
    ("encoding", "expected"), [("utf-8", 5), ("utf-16", 3), ("utf-32", 2)]
)
def test_position_uses_unicode_characters_and_converts_for_server(
    tmp_path, encoding, expected
):
    path = tmp_path / "sample.py"
    path.write_text("a😀target\n")
    mode = LanguageMode()
    catalog = tools(
        tmp_path,
        endpoint(mode, "ty", [".py"], {"definitionProvider": True}, encoding),
    )
    response, value = result(
        catalog["lsp_goto_definition"],
        {"path": "sample.py", "line": 1, "character": 3},
    )
    assert not response.failed
    assert mode.requests[0][2] == {
        "textDocument": {"uri": path.as_uri()},
        "position": {"line": 0, "character": expected},
    }
    assert value["results"][0]["server"] == "ty"
    assert value["results"][0]["position_encoding"] == encoding


@pytest.mark.parametrize(
    "arguments",
    [
        {"path": "sample.py", "line": True, "character": 1},
        {"path": "sample.py", "line": 0, "character": 1},
        {"path": "sample.py", "line": 2, "character": 1},
        {"path": "sample.py", "line": 1, "character": 99},
        {"path": "sample.py", "line": 1, "character": 1, "extra": 1},
        {"path": "sample.ts", "line": 1, "character": 1},
    ],
)
def test_invalid_arguments_never_dispatch(tmp_path, arguments):
    (tmp_path / "sample.py").write_text("symbol")
    (tmp_path / "sample.ts").write_text("symbol")
    mode = LanguageMode()
    catalog = tools(
        tmp_path, endpoint(mode, "ty", [".py"], {"hoverProvider": True})
    )
    response, _value = result(catalog["lsp_hover"], arguments)
    assert response.failed
    assert mode.requests == []


def test_rename_returns_proposed_edits_without_writing(tmp_path):
    path = tmp_path / "sample.py"
    path.write_text("symbol")
    mode = LanguageMode()
    catalog = tools(
        tmp_path,
        endpoint(
            mode, "ty", [".py"], {"renameProvider": {"prepareProvider": True}}
        ),
    )
    assert "lsp_prepare_rename" in catalog
    response, _value = result(
        catalog["lsp_rename"],
        {"path": "sample.py", "line": 1, "character": 1, "new_name": "new"},
    )
    assert not response.failed
    assert mode.requests[0][2]["newName"] == "new"
    assert path.read_text() == "symbol"
    assert "does not apply" in catalog["lsp_rename"].description


def test_resolve_routes_opaque_item_to_explicit_source(tmp_path):
    (tmp_path / "sample.py").write_text("symbol")
    mode = LanguageMode()
    catalog = tools(
        tmp_path,
        endpoint(
            mode,
            "ty",
            [".py"],
            {"completionProvider": {"resolveProvider": True}},
        ),
        endpoint(mode, "other", [".py"], {"completionProvider": {}}),
    )
    item = {"label": "symbol", "data": {"opaque": [1, 2]}}
    response, _value = result(
        catalog["lsp_resolve_completion"],
        {"path": "sample.py", "server": "ty", "item": item},
    )
    assert not response.failed
    assert mode.requests[0][:3] == ("ty", "completionItem/resolve", item)
    response, _value = result(
        catalog["lsp_resolve_completion"],
        {"path": "sample.py", "server": "other", "item": item},
    )
    assert response.failed
    assert len(mode.requests) == 1


def test_diagnostics_aggregate_once_per_mode(tmp_path):
    (tmp_path / "sample.py").write_text("symbol")
    mode = LanguageMode()
    catalog = tools(
        tmp_path,
        endpoint(mode, "ty", [".py"], {}),
        endpoint(mode, "ruff", [".py"], {}),
    )
    response, value = result(catalog["lsp_diagnostics"], {"path": "sample.py"})
    assert not response.failed
    assert len(mode.requests) == 1
    assert value["results"][0]["result"] == [{"message": "example diagnostic"}]


def test_range_is_validated_before_dispatch(tmp_path):
    (tmp_path / "sample.py").write_text("symbol\n")
    mode = LanguageMode()
    catalog = tools(
        tmp_path,
        endpoint(
            mode, "ruff", [".py"], {"documentRangeFormattingProvider": True}
        ),
    )
    response, _value = result(
        catalog["lsp_range_formatting"],
        {
            "path": "sample.py",
            "start_line": 1,
            "start_character": 5,
            "end_line": 1,
            "end_character": 2,
            "tab_size": 4,
            "insert_spaces": True,
        },
    )
    assert response.failed
    assert mode.requests == []


def test_empty_capability_union_has_diagnostics_only(tmp_path):
    assert catalog_for(tmp_path, ()) == ()
    mode = LanguageMode()
    catalog = tools(
        tmp_path,
        endpoint(
            mode,
            "ty",
            [".py"],
            {
                "definitionProvider": False,
                "semanticTokensProvider": {"range": True, "full": False},
            },
        ),
    )
    assert set(catalog) == {"lsp_diagnostics", "lsp_semantic_tokens_range"}


@pytest.mark.parametrize(
    ("tool", "capabilities", "arguments", "method", "extra"),
    [
        (
            "find_references",
            {"referencesProvider": True},
            {"line": 1, "character": 1, "include_declaration": False},
            "textDocument/references",
            {"context": {"includeDeclaration": False}},
        ),
        (
            "completion",
            {"completionProvider": {}},
            {"line": 1, "character": 1, "trigger_character": "."},
            "textDocument/completion",
            {"context": {"triggerKind": 2, "triggerCharacter": "."}},
        ),
        (
            "workspace_symbols",
            {"workspaceSymbolProvider": True},
            {"query": "Foo"},
            "workspace/symbol",
            {"query": "Foo"},
        ),
        (
            "formatting",
            {"documentFormattingProvider": True},
            {"tab_size": 2, "insert_spaces": False},
            "textDocument/formatting",
            {"options": {"tabSize": 2, "insertSpaces": False}},
        ),
        (
            "selection_ranges",
            {"selectionRangeProvider": True},
            {"positions": [{"line": 1, "character": 2}]},
            "textDocument/selectionRange",
            {"positions": [{"line": 0, "character": 1}]},
        ),
        (
            "incoming_calls",
            {"callHierarchyProvider": True},
            {"server": "test", "item": {"name": "Foo", "data": {"opaque": 1}}},
            "callHierarchy/incomingCalls",
            {"item": {"name": "Foo", "data": {"opaque": 1}}},
        ),
        (
            "subtypes",
            {"typeHierarchyProvider": True},
            {"server": "test", "item": {"name": "Foo"}},
            "typeHierarchy/subtypes",
            {"item": {"name": "Foo"}},
        ),
    ],
)
def test_parameter_families_preserve_native_lsp_shapes(
    tmp_path, tool, capabilities, arguments, method, extra
):
    (tmp_path / "sample.py").write_text("symbol\n")
    mode = LanguageMode()
    catalog = tools(tmp_path, endpoint(mode, "test", [".py"], capabilities))
    response, _value = result(
        catalog[f"lsp_{tool}"], {"path": "sample.py", **arguments}
    )
    assert not response.failed
    assert mode.requests[0][1] == method
    assert {key: mode.requests[0][2][key] for key in extra} == extra


def test_actions_and_token_legends_are_returned_without_execution(tmp_path):
    (tmp_path / "sample.py").write_text("symbol\n")
    mode = LanguageMode()
    legend = {"tokenTypes": ["variable"], "tokenModifiers": []}
    catalog = tools(
        tmp_path,
        endpoint(
            mode,
            "test",
            [".py"],
            {
                "codeActionProvider": {},
                "semanticTokensProvider": {"full": {}, "legend": legend},
            },
        ),
    )
    response, _value = result(
        catalog["lsp_code_actions"],
        {
            "path": "sample.py",
            "start_line": 1,
            "start_character": 1,
            "end_line": 1,
            "end_character": 3,
            "only": ["quickfix"],
        },
    )
    assert not response.failed
    assert mode.requests[0][2]["context"] == {
        "diagnostics": [],
        "triggerKind": 1,
        "only": ["quickfix"],
    }
    assert mode.requests[0][2]["range"] == {
        "start": {"line": 0, "character": 0},
        "end": {"line": 0, "character": 2},
    }
    response, value = result(
        catalog["lsp_semantic_tokens"], {"path": "sample.py"}
    )
    assert not response.failed
    assert value["results"][0]["legend"] == legend
    assert len(mode.requests) == 2


class Cancelled:
    is_cancelled = True


def test_cancelled_call_has_no_language_server_effect(tmp_path):
    (tmp_path / "sample.py").write_text("symbol\n")
    mode = LanguageMode()
    catalog = tools(
        tmp_path, endpoint(mode, "test", [".py"], {"hoverProvider": True})
    )
    response, value = result(
        catalog["lsp_hover"],
        {"path": "sample.py", "line": 1, "character": 1},
        Cancelled(),
    )
    assert response.failed
    assert "interrupted" in value["error"]
    assert mode.requests == []


def test_malformed_resolve_capability_is_not_advertised(tmp_path):
    mode = LanguageMode()
    catalog = tools(
        tmp_path,
        endpoint(
            mode,
            "test",
            [".py"],
            {"completionProvider": {"resolveProvider": {}}},
        ),
    )
    assert "lsp_completion" in catalog
    assert "lsp_resolve_completion" not in catalog


def test_ambiguous_source_identity_is_rejected_at_catalog_creation(tmp_path):
    mode = LanguageMode()
    with pytest.raises(ValueError, match="duplicate"):
        catalog_for(
            tmp_path,
            (
                endpoint(mode, "ty", [".py"], {}),
                endpoint(LanguageMode(), "ty", [".py"], {}),
            ),
        )


def test_unknown_position_encoding_is_rejected_before_publication(tmp_path):
    mode = LanguageMode()
    with pytest.raises(ValueError, match="encoding"):
        catalog_for(tmp_path, (endpoint(mode, "ty", [".py"], {}, "unknown"),))


@pytest.mark.parametrize(
    ("name", "capabilities", "arguments", "method", "fields"),
    [
        (
            "on_type_formatting",
            {
                "documentOnTypeFormattingProvider": {
                    "firstTriggerCharacter": ";"
                }
            },
            {
                "line": 1,
                "character": 2,
                "trigger_character": ";",
                "tab_size": 4,
                "insert_spaces": True,
            },
            "textDocument/onTypeFormatting",
            {"ch": ";", "options": {"tabSize": 4, "insertSpaces": True}},
        ),
        (
            "semantic_tokens_delta",
            {"semanticTokensProvider": {"full": {"delta": True}, "legend": {}}},
            {"server": "test", "previous_result_id": "prior"},
            "textDocument/semanticTokens/full/delta",
            {"previousResultId": "prior"},
        ),
        (
            "workspace_diagnostics",
            {"diagnosticProvider": {"workspaceDiagnostics": True}},
            {"server": "test", "previous_result_ids": []},
            "workspace/diagnostic",
            {"previousResultIds": []},
        ),
    ],
)
def test_additional_standard_queries(
    tmp_path, name, capabilities, arguments, method, fields
):
    source = tmp_path / "sample.py"
    source.write_text("symbol\n")
    mode = LanguageMode()
    catalog = tools(tmp_path, endpoint(mode, "test", [".py"], capabilities))
    response, _value = result(
        catalog[f"lsp_{name}"], {"path": str(source), **arguments}
    )
    assert not response.failed
    assert mode.requests[0][1] == method
    for key, value in fields.items():
        assert mode.requests[0][2][key] == value
    assert source.read_text() == "symbol\n"

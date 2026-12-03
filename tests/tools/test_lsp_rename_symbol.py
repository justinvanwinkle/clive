import json
from copy import deepcopy

from clive.constants import SUBAGENT_READ_TOOLS
from clive.editing.lsp_proposals import LspEditProposals
from clive.editing.undo import UndoManager
from clive.tools.server import ToolClient
from tests.tool_server import make_builtin_server
from tests.tool_server import run_tool

CAPABILITIES = {
    "documentSymbolProvider": True,
    "renameProvider": {"prepareProvider": True},
}


def position(line, character):
    return {"line": line, "character": character}


def span(start, end):
    return {"start": position(*start), "end": position(*end)}


def hierarchical(name, start, end, children=()):
    return {
        "name": name,
        "kind": 5,
        "range": span(start, end),
        "selectionRange": span(start, end),
        "children": list(children),
    }


def rename_edit(start=(0, 0), end=(0, 3), new_text="new"):
    return {"range": span(start, end), "newText": new_text}


class FakeIntentMode:
    def __init__(self, symbols, prepare, edits):
        self._symbols = symbols
        self._prepare = prepare
        self._edits = edits
        self.requests = []
        self.records = []

    def declared_capabilities(self):
        return self.records

    def request_lsp(
        self, server, method, params, *, path, source_text, cancel=None
    ):
        assert source_text == path.read_bytes().decode("utf-8")
        self.requests.append((server, method, deepcopy(params)))
        if method == "textDocument/documentSymbol":
            return deepcopy(self._symbols)
        if method == "textDocument/prepareRename":
            if isinstance(self._prepare, Exception):
                raise self._prepare
            return deepcopy(self._prepare)
        message = f"unexpected method: {method}"
        raise AssertionError(message)

    def request_lsp_with_documents(
        self, server, method, params, *, path, source_text, cancel=None
    ):
        assert source_text == path.read_bytes().decode("utf-8")
        self.requests.append((server, method, deepcopy(params)))
        assert method == "textDocument/rename"
        uri = params["textDocument"]["uri"]
        return {"changes": {uri: deepcopy(self._edits)}}, {}

    def notify_changes(self, event, *, cancel=None):
        return {}

    def diagnostics(self, path, *, cancel=None):
        return []


def client_for(tmp_path, *specs):
    proposals = LspEditProposals(tmp_path / "proposals")
    undo = UndoManager(tmp_path / "undo")
    endpoints = tuple(
        (
            mode,
            {
                "server": name,
                "extensions": [".py"],
                "position_encoding": "utf-16",
                "capabilities": capabilities,
            },
        )
        for name, mode, capabilities in specs
    )
    for mode, record in endpoints:
        mode.records.append(record)
    server = make_builtin_server(
        tmp_path,
        undo,
        lsp_proposals=proposals,
        lsp_intent_endpoints=endpoints,
        modes=tuple(mode for _name, mode, _capabilities in specs),
    )
    return ToolClient(server)


def call(client, **arguments):
    return json.loads(
        run_tool(
            client,
            "lsp_rename_symbol",
            {"expect": {"expected_bytes": 20000}, **arguments},
        ).text
    )


def test_applies_unique_symbol_rename_and_undoes(tmp_path):
    source = tmp_path / "source.py"
    source.write_text("old = 1\n")
    mode = FakeIntentMode(
        [hierarchical("old", (0, 0), (0, 3))],
        {"range": span((0, 0), (0, 3)), "placeholder": "old"},
        [rename_edit()],
    )
    client = client_for(tmp_path, ("test", mode, CAPABILITIES))
    result = call(
        client, path="source.py", symbol="old", new_name="new", key="rename-old"
    )
    assert result["status"] == "applied"
    assert result["server"] == "test"
    assert result["symbol"] == "old"
    assert result["key"] == "rename-old"
    assert result["proposal_id"]
    assert result["undoable"] is True
    assert source.read_text() == "new = 1\n"
    assert "-old = 1" in result["diff"]
    assert "+new = 1" in result["diff"]
    rename = next(
        request
        for request in mode.requests
        if request[1] == "textDocument/rename"
    )
    assert rename[2]["position"] == position(0, 0)
    assert rename[2]["newName"] == "new"
    run_tool(
        client,
        "fs",
        {
            "ops": [{"key": "undo-rename", "op": "undo", "of": "rename-old"}],
            "expect": {"expected_bytes": 20000},
        },
    )
    assert source.read_text() == "old = 1\n"


def test_bare_name_resolves_nested_symbol(tmp_path):
    source = tmp_path / "source.py"
    source.write_text("class A:\n    def close(self):\n        pass\n")
    method = hierarchical("close", (1, 8), (1, 13))
    symbols = [hierarchical("A", (0, 0), (2, 12), [method])]
    mode = FakeIntentMode(
        symbols,
        {"range": span((1, 8), (1, 13))},
        [rename_edit((1, 8), (1, 13), "shut")],
    )
    client = client_for(tmp_path, ("test", mode, CAPABILITIES))
    result = call(
        client,
        path="source.py",
        symbol="close",
        new_name="shut",
        key="rename-close",
    )
    assert result["status"] == "applied"
    assert result["symbol"] == "A.close"
    assert "def shut(self):" in source.read_text()
    rename = next(
        request
        for request in mode.requests
        if request[1] == "textDocument/rename"
    )
    assert rename[2]["position"] == position(1, 8)


def test_ambiguous_name_returns_candidates(tmp_path):
    source = tmp_path / "source.py"
    source.write_text("class A:\n    pass\nclass B:\n    pass\n")
    symbols = [
        hierarchical(
            "A", (0, 0), (1, 8), [hierarchical("close", (0, 6), (0, 7))]
        ),
        hierarchical(
            "B", (2, 0), (3, 8), [hierarchical("close", (2, 6), (2, 7))]
        ),
    ]
    mode = FakeIntentMode(symbols, None, [rename_edit()])
    client = client_for(tmp_path, ("test", mode, CAPABILITIES))
    result = call(
        client,
        path="source.py",
        symbol="close",
        new_name="shut",
        key="rename-close",
    )
    assert result["status"] == "ambiguous"
    assert result["candidates"] == ["A.close", "B.close"]
    assert source.read_text() == "class A:\n    pass\nclass B:\n    pass\n"
    assert [request[1] for request in mode.requests] == [
        "textDocument/documentSymbol"
    ]


def test_no_match_suggests_same_final_segment(tmp_path):
    source = tmp_path / "source.py"
    source.write_text("old = 1\n")
    symbols = [
        hierarchical(
            "A", (0, 0), (0, 7), [hierarchical("close", (0, 0), (0, 3))]
        ),
        hierarchical("other", (0, 0), (0, 3)),
    ]
    mode = FakeIntentMode(symbols, None, [rename_edit()])
    client = client_for(tmp_path, ("test", mode, CAPABILITIES))
    result = call(
        client,
        path="source.py",
        symbol="Other.close",
        new_name="shut",
        key="rename-missing",
    )
    assert result["status"] == "no_match"
    assert result["candidates"] == ["A.close"]
    assert source.read_text() == "old = 1\n"


def test_prepare_refusal_is_no_match(tmp_path):
    source = tmp_path / "source.py"
    source.write_text("old = 1\n")
    mode = FakeIntentMode(
        [hierarchical("old", (0, 0), (0, 3))], None, [rename_edit()]
    )
    client = client_for(tmp_path, ("test", mode, CAPABILITIES))
    result = call(
        client, path="source.py", symbol="old", new_name="new", key="rename-old"
    )
    assert result["status"] == "no_match"
    assert source.read_text() == "old = 1\n"
    assert "textDocument/rename" not in [
        request[1] for request in mode.requests
    ]


def test_flat_symbol_information_resolves_container(tmp_path):
    source = tmp_path / "source.py"
    source.write_text("old = 1\n")
    symbols = [
        {
            "name": "cmd",
            "kind": 6,
            "containerName": "Class",
            "location": {
                "uri": "file:///unused",
                "range": span((0, 0), (0, 3)),
            },
        }
    ]
    mode = FakeIntentMode(
        symbols, {"range": span((0, 0), (0, 3))}, [rename_edit()]
    )
    client = client_for(tmp_path, ("test", mode, CAPABILITIES))
    result = call(
        client,
        path="source.py",
        symbol="Class.cmd",
        new_name="new",
        key="rename-cmd",
    )
    assert result["status"] == "applied"
    assert result["symbol"] == "Class.cmd"
    assert source.read_text() == "new = 1\n"


def test_without_prepare_provider_skips_gate(tmp_path):
    source = tmp_path / "source.py"
    source.write_text("old = 1\n")
    capabilities = {"documentSymbolProvider": True, "renameProvider": True}
    mode = FakeIntentMode(
        [hierarchical("old", (0, 0), (0, 3))], None, [rename_edit()]
    )
    client = client_for(tmp_path, ("test", mode, capabilities))
    result = call(
        client, path="source.py", symbol="old", new_name="new", key="rename-old"
    )
    assert result["status"] == "applied"
    assert "textDocument/prepareRename" not in [
        request[1] for request in mode.requests
    ]


def test_multi_server_requires_server_argument(tmp_path):
    source = tmp_path / "source.py"
    source.write_text("old = 1\n")
    first = FakeIntentMode(
        [hierarchical("old", (0, 0), (0, 3))],
        {"range": span((0, 0), (0, 3))},
        [rename_edit()],
    )
    second = FakeIntentMode(
        [hierarchical("old", (0, 0), (0, 3))],
        {"range": span((0, 0), (0, 3))},
        [rename_edit()],
    )
    client = client_for(
        tmp_path, ("one", first, CAPABILITIES), ("two", second, CAPABILITIES)
    )
    refused = call(
        client, path="source.py", symbol="old", new_name="new", key="rename-old"
    )
    assert "several language servers" in refused["error"]
    assert source.read_text() == "old = 1\n"
    result = call(
        client,
        path="source.py",
        symbol="old",
        new_name="new",
        key="rename-old",
        server="two",
    )
    assert result["status"] == "applied"
    assert result["server"] == "two"
    assert first.requests == []
    assert source.read_text() == "new = 1\n"


def test_duplicate_key_rejected(tmp_path):
    source = tmp_path / "source.py"
    source.write_text("old = 1\n")
    mode = FakeIntentMode(
        [hierarchical("old", (0, 0), (0, 3))],
        {"range": span((0, 0), (0, 3))},
        [rename_edit()],
    )
    client = client_for(tmp_path, ("test", mode, CAPABILITIES))
    first = call(
        client, path="source.py", symbol="old", new_name="new", key="rename-old"
    )
    assert first["status"] == "applied"
    again = call(
        client,
        path="source.py",
        symbol="old",
        new_name="newer",
        key="rename-old",
    )
    assert "duplicate key" in again["error"]


def test_rename_rechecks_key_after_language_server_discovery(tmp_path):
    source = tmp_path / "source.py"
    source.write_text("old = 1\n")

    class ConcurrentFilesystemMode(FakeIntentMode):
        def request_lsp_with_documents(
            self, server, method, params, *, path, source_text, cancel=None
        ):
            result = run_tool(
                client,
                "fs",
                {
                    "ops": [{"key": "shared", "op": "read", "path": path.name}],
                    "expect": {"expected_bytes": 20000},
                },
            )
            assert result.details["results"][0]["status"] == "ok"
            return super().request_lsp_with_documents(
                server,
                method,
                params,
                path=path,
                source_text=source_text,
                cancel=cancel,
            )

    mode = ConcurrentFilesystemMode(
        [hierarchical("old", (0, 0), (0, 3))],
        {"range": span((0, 0), (0, 3))},
        [rename_edit()],
    )
    client = client_for(tmp_path, ("test", mode, CAPABILITIES))
    result = call(
        client, path="source.py", symbol="old", new_name="new", key="shared"
    )
    assert result["status"] == "error"
    assert "duplicate key" in result["reason"]
    assert source.read_text() == "old = 1\n"


def test_no_tool_without_rename_capability(tmp_path):
    mode = FakeIntentMode([], None, [])
    client = client_for(
        tmp_path, ("test", mode, {"documentFormattingProvider": True})
    )
    names = [tool["name"] for tool in client.responses_tools()]
    assert "lsp_rename_symbol" not in names


def test_intent_tool_hidden_from_read_only_subagents():
    assert "lsp_rename_symbol" not in SUBAGENT_READ_TOOLS

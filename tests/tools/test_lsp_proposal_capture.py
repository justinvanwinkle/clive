from copy import deepcopy

import pytest

from clive.lsp_documents import DocumentSnapshot
from clive.tools.lsp import create_lsp_tools
from tests.tool_server import execute_tool


def edit(text="new"):
    return {
        "range": {
            "start": {"line": 0, "character": 0},
            "end": {"line": 0, "character": 3},
        },
        "newText": text,
    }


class ProposalStore:
    def __init__(self, failure=None):
        self.saved = []
        self.failure = failure

    def capture(self, value, **metadata):
        if self.failure is not None:
            raise self.failure
        self.saved.append((deepcopy(value), deepcopy(metadata)))
        return {
            "proposal_id": str(len(self.saved)),
            "preview": "-old\n+new",
            "files": [str(metadata["source_path"])],
        }


class ProposalMode:
    def __init__(self, result, path):
        self.result = result
        self.path = path
        self.requests = []

    def request_lsp_with_documents(
        self,
        server,
        method,
        params,
        *,
        path=None,
        source_text=None,
        cancel=None,
    ):
        self.requests.append((server, method, deepcopy(params)))
        return self.result, {self.path.as_uri(): DocumentSnapshot(4, "old\r\n")}


def query(tmp_path, name, result, store, **arguments):
    path = tmp_path / "source.py"
    path.write_bytes(b"old\r\n")
    mode = ProposalMode(result, path)
    record = {
        "server": "test",
        "extensions": [".py"],
        "position_encoding": "utf-16",
        "capabilities": {
            "renameProvider": True,
            "codeActionProvider": {"resolveProvider": True},
            "completionProvider": {"resolveProvider": True},
            "documentFormattingProvider": True,
            "inlayHintProvider": {"resolveProvider": True},
            "colorProvider": True,
        },
    }

    class Registry:
        def endpoints(self, root):
            assert root == tmp_path
            return ((mode, record),)

    tools = {
        tool.name: tool
        for tool in create_lsp_tools(
            tmp_path,
            ((mode, record),),
            proposals=store,
            workspace_modes=Registry(),
        )
    }
    value = execute_tool(
        tools[f"lsp_{name}"],
        {"path": str(path), **arguments},
        directory=tmp_path,
    )
    assert not value.failed, value
    assert path.read_bytes() == b"old\r\n"
    return value.details["results"][0], mode


def test_code_actions_capture_alternatives_without_changing_native_results(
    tmp_path,
):
    path = tmp_path / "source.py"
    actions = [
        {"title": "First", "edit": {"changes": {path.as_uri(): [edit()]}}},
        {
            "title": "Second",
            "edit": {"changes": {path.as_uri(): [edit("two")]}},
        },
        {"title": "Command", "command": "do-not-execute"},
    ]
    original = deepcopy(actions)
    store = ProposalStore()
    result, _mode = query(
        tmp_path,
        "code_actions",
        actions,
        store,
        start_line=1,
        start_character=1,
        end_line=1,
        end_character=4,
    )
    assert result["result"] == original == actions
    assert len(store.saved) == 2
    assert [item["proposal_id"] for item in result["proposals"]] == ["1", "2"]
    assert [item["selector"] for item in result["proposals"]] == [
        "/0/edit",
        "/1/edit",
    ]
    assert store.saved[0][1]["documents"][path.as_uri()] == DocumentSnapshot(
        4, "old\r\n"
    )


def test_formatting_captures_one_proposal_for_all_edits(tmp_path):
    store = ProposalStore()
    edits = [
        edit(),
        {
            **edit("!"),
            "range": {
                "start": {"line": 0, "character": 3},
                "end": {"line": 0, "character": 3},
            },
        },
    ]
    result, _mode = query(
        tmp_path, "formatting", edits, store, tab_size=4, insert_spaces=True
    )
    assert len(result["proposals"]) == 1
    assert store.saved[0][0] == edits


def test_resolved_code_action_keeps_original_opaque_item(tmp_path):
    store = ProposalStore()
    item = {"title": "Fix", "data": {"opaque": [1, 2]}}
    resolved = {**item, "edit": {"changes": {}}}
    result, mode = query(
        tmp_path,
        "resolve_code_action",
        resolved,
        store,
        server="test",
        item=item,
    )
    assert mode.requests[0][2] == item
    assert item == {"title": "Fix", "data": {"opaque": [1, 2]}}
    assert "proposals" not in result


def test_completion_insert_replace_are_separate_explicit_choices(tmp_path):
    store = ProposalStore()
    insert = {
        "start": {"line": 0, "character": 0},
        "end": {"line": 0, "character": 0},
    }
    replace = edit()["range"]
    items = [
        {
            "label": "new",
            "data": {"opaque": 1},
            "textEdit": {
                "newText": "new",
                "insert": insert,
                "replace": replace,
            },
        }
    ]
    result, _mode = query(
        tmp_path, "completion", items, store, line=1, character=1
    )
    assert [item["selector"] for item in result["proposals"]] == [
        "/0/textEdit/insert",
        "/0/textEdit/replace",
    ]
    assert store.saved[0][0] == [{"range": insert, "newText": "new"}]
    assert store.saved[1][0] == [{"range": replace, "newText": "new"}]
    assert result["result"] == items


def test_completion_list_defaults_and_additional_edits_are_one_proposal(
    tmp_path,
):
    store = ProposalStore()
    response = {
        "isIncomplete": False,
        "itemDefaults": {"editRange": edit()["range"]},
        "items": [{"label": "new", "additionalTextEdits": [edit("import")]}],
    }
    result, _mode = query(
        tmp_path, "completion", response, store, line=1, character=1
    )
    assert len(result["proposals"]) == 1
    assert store.saved[0][0] == [edit(), edit("import")]


@pytest.mark.parametrize(
    "item",
    [
        {"label": "snippet", "insertTextFormat": 2, "textEdit": edit("${1:x}")},
        {"label": "implicit", "additionalTextEdits": [edit()]},
    ],
)
def test_completion_without_literal_primary_edit_is_not_guessed(tmp_path, item):
    store = ProposalStore()
    result, _mode = query(
        tmp_path, "resolve_completion", item, store, server="test", item=item
    )
    assert "proposal_errors" in result
    assert "proposals" not in result
    assert store.saved == []
    assert result["result"] == item


def test_each_inlay_hint_is_a_separate_proposal(tmp_path):
    store = ProposalStore()
    items = [{"textEdits": [edit("one")]}, {"textEdits": [edit("two")]}]
    result, _mode = query(
        tmp_path,
        "inlay_hints",
        items,
        store,
        start_line=1,
        start_character=1,
        end_line=1,
        end_character=4,
    )
    assert len(result["proposals"]) == 2
    assert [saved[0] for saved in store.saved] == [[edit("one")], [edit("two")]]


def test_empty_formatting_result_creates_no_proposal(tmp_path):
    store = ProposalStore()
    result, _mode = query(
        tmp_path, "formatting", [], store, tab_size=4, insert_spaces=True
    )
    assert "proposals" not in result
    assert store.saved == []


@pytest.mark.parametrize(
    "native", [{"items": None}, {"items": [{}], "itemDefaults": None}]
)
def test_malformed_completion_shape_has_proposal_error_without_losing_result(
    tmp_path, native
):
    store = ProposalStore()
    result, _mode = query(
        tmp_path, "completion", native, store, line=1, character=1
    )
    assert result["result"] == native
    assert result["proposal_errors"]
    assert store.saved == []


@pytest.mark.parametrize(
    "error", [ValueError("stale source"), OSError("missing")]
)
def test_capture_failure_keeps_raw_edit_and_explains_no_proposal(
    tmp_path, error
):
    store = ProposalStore(error)
    result, _mode = query(
        tmp_path, "formatting", [edit()], store, tab_size=4, insert_spaces=True
    )
    assert result["result"] == [edit()]
    assert str(error) in result["proposal_errors"][0]["proposal_error"]
    assert "proposals" not in result

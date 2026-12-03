import json

from clive.editing.lsp_proposals import LspEditProposals
from clive.editing.undo import UndoManager
from clive.modes.python import PythonMode
from clive.tools.lsp import create_lsp_tools
from clive.tools.server import ToolClient
from clive.worker_thread import Shutdown
from clive.workspace_modes import WorkspaceModes
from tests.tool_server import make_builtin_server
from tests.tool_server import run_tool


def fs(client, key, operation, **fields):
    return run_tool(
        client,
        "fs",
        {
            "ops": [{"key": key, "op": operation, **fields}],
            "expect": {"expected_bytes": 20000},
        },
    ).text


class DiagnosticObserver:
    def __init__(self):
        self.changes = []

    def notify_changes(self, event, *, cancel=None):
        self.changes.extend(event["changes"])
        return {
            change["path"]: [{"message": "checked", "severity": 3}]
            for change in event["changes"]
        }


def test_proposal_uses_fs_history_diffs_diagnostics_and_undo(tmp_path):
    source = tmp_path / "source.py"
    source.write_text("old = 1\n")
    proposals = LspEditProposals(tmp_path / "proposals")
    proposal = proposals.capture(
        [
            {
                "range": {
                    "start": {"line": 0, "character": 0},
                    "end": {"line": 0, "character": 3},
                },
                "newText": "new",
            }
        ],
        source_path=source,
        server="test",
        position_encoding="utf-16",
    )
    assert source.read_text() == "old = 1\n"
    undo = UndoManager(tmp_path / "undo")
    observer = DiagnosticObserver()
    server = make_builtin_server(
        tmp_path, undo, lsp_proposals=proposals, modes=(observer,)
    )
    client = ToolClient(server)
    result = fs(
        client,
        "apply-rename",
        "apply_lsp_edit",
        proposal_id=proposal["proposal_id"],
    )
    assert source.read_text() == "new = 1\n"
    assert "-old = 1" in result and "+new = 1" in result
    assert "checked" in result
    assert undo.keys() == frozenset({"apply-rename"})
    assert observer.changes == [{"path": str(source), "kind": "modified"}]
    reverted = fs(client, "undo-rename", "undo", of="apply-rename")
    assert "reverted" in reverted
    assert source.read_text() == "old = 1\n"
    assert observer.changes[-1] == {"path": str(source), "kind": "modified"}
    fs(
        client,
        "apply-again",
        "apply_lsp_edit",
        proposal_id=proposal["proposal_id"],
    )
    assert source.read_text() == "old = 1\n"


def test_stale_multifile_proposal_writes_nothing(tmp_path):
    first = tmp_path / "first.py"
    second = tmp_path / "second.py"
    first.write_text("old\n")
    second.write_text("old\n")
    edit = [
        {
            "range": {
                "start": {"line": 0, "character": 0},
                "end": {"line": 0, "character": 3},
            },
            "newText": "new",
        }
    ]
    proposals = LspEditProposals(tmp_path / "proposals")
    proposal = proposals.capture(
        {"changes": {first.as_uri(): edit, second.as_uri(): edit}},
        source_path=first,
        server="test",
        position_encoding="utf-16",
    )
    second.write_text("external edit\n")
    undo = UndoManager(tmp_path / "undo")
    client = ToolClient(
        make_builtin_server(tmp_path, undo, lsp_proposals=proposals)
    )
    fs(
        client,
        "apply-stale",
        "apply_lsp_edit",
        proposal_id=proposal["proposal_id"],
    )
    assert first.read_text() == "old\n"
    assert second.read_text() == "external edit\n"
    assert not undo.keys()


def test_real_lsp_rename_can_be_applied_by_id_and_undone(tmp_path):
    source = tmp_path / "source.py"
    original = "def answer():\n    return 42\n\nvalue = answer()\n"
    source.write_text(original)
    proposals = LspEditProposals(tmp_path / "proposals")
    undo = UndoManager(tmp_path / "undo")
    with Shutdown() as shutdown:
        with PythonMode(
            tmp_path,
            ["ty", "server"],
            shutdown=shutdown,
            reader_shutdown_timeout_seconds=2,
            request_timeout_seconds=10,
        ) as mode:
            tools = create_lsp_tools(
                tmp_path,
                ((mode, record) for record in mode.declared_capabilities()),
                proposals=proposals,
                workspace_modes=WorkspaceModes(tmp_path, lambda _: (mode,)),
            )
            server = make_builtin_server(
                tmp_path,
                undo,
                lsp_proposals=proposals,
                extra_tools=tools,
                modes=(mode,),
            )
            client = ToolClient(server)
            result = json.loads(
                run_tool(
                    client,
                    "lsp_rename",
                    {
                        "path": str(source),
                        "line": 4,
                        "character": 10,
                        "new_name": "renamed",
                        "expect": {"expected_bytes": 20000},
                    },
                ).text
            )
            proposal = result["results"][0]["proposals"][0]
            assert source.read_text() == original
            fs(
                client,
                "rename",
                "apply_lsp_edit",
                proposal_id=proposal["proposal_id"],
            )
            assert source.read_text() == original.replace("answer", "renamed")
            assert undo.keys() == frozenset({"rename"})
            fs(client, "undo", "undo", of="rename")
            assert source.read_text() == original

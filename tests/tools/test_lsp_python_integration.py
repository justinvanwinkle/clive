import json

from clive.editing.lsp_proposals import LspEditProposals
from clive.modes.python import PythonMode
from clive.tools.lsp import create_lsp_tools
from clive.worker_thread import Shutdown
from clive.workspace_modes import WorkspaceModes
from tests.tool_server import execute_tool


def test_real_python_definition_and_rename_are_proposals(tmp_path):
    source = tmp_path / "sample.py"
    original = "def answer():\n    return 42\n\nvalue = answer()\n"
    source.write_text(original)
    proposals = LspEditProposals(tmp_path / "proposals")
    with Shutdown() as shutdown:
        with PythonMode(
            tmp_path,
            ["ty", "server"],
            shutdown=shutdown,
            reader_shutdown_timeout_seconds=2,
            request_timeout_seconds=10,
        ) as mode:
            tools = {
                tool.name: tool
                for tool in create_lsp_tools(
                    tmp_path,
                    ((mode, record) for record in mode.declared_capabilities()),
                    proposals=proposals,
                    workspace_modes=WorkspaceModes(tmp_path, lambda _: (mode,)),
                )
            }
            before = json.dumps([
                tool.responses_definition() for tool in tools.values()
            ])
            arguments = {"path": str(source), "line": 4, "character": 10}
            response = execute_tool(
                tools["lsp_goto_definition"], arguments, directory=tmp_path
            )
            assert not response.failed, response
            locations = response.details["results"]
            result = locations[0]["result"]
            assert result
            location = result[0] if isinstance(result, list) else result
            assert (
                location.get("targetUri", location.get("uri"))
                == source.as_uri()
            )
            target = location.get("targetSelectionRange", location.get("range"))
            assert target["start"] == {"line": 0, "character": 4}
            renamed = execute_tool(
                tools["lsp_rename"],
                {**arguments, "new_name": "renamed_answer"},
                directory=tmp_path,
            )
            assert not renamed.failed, renamed
            edits = renamed.details["results"][0]["result"]
            assert "renamed_answer" in json.dumps(edits)
            captured = renamed.details["results"][0]["proposals"]
            assert len(captured) == 1
            (edit,) = proposals.application_records(captured[0]["proposal_id"])
            assert "renamed_answer" in edit.after
            assert edit.path == source
            assert edit.before == original
            assert source.read_text() == original
            assert (
                json.dumps([
                    tool.responses_definition() for tool in tools.values()
                ])
                == before
            )

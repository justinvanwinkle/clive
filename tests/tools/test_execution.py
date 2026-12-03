from clive.providers.http import Cancellation
from clive.tools.execution import ToolWork
from clive.tools.result import ToolResult
from clive.tools.tool import ToolOperation
from clive.worker_thread import Shutdown


class FileWrite(ToolOperation):
    def __init__(self, path):
        self.path = path

    def execute(self, cancel, output_path=None):
        self.path.write_text("written")
        cancel.cancel()
        return ToolResult.from_details({"path": str(self.path)})


def test_cancel_before_background_tool_execution_skips_file_write(tmp_path):
    path = tmp_path / "effect"
    cancel = Cancellation()
    cancel.cancel()
    with Shutdown() as shutdown:
        result, status, _ = ToolWork(
            FileWrite(path), tmp_path, shutdown=shutdown
        ).run_background(cancel, tmp_path / "output")

    assert not path.exists()
    assert status == "interrupted"
    assert result.failed


def test_cancel_after_file_write_preserves_tool_result(tmp_path):
    path = tmp_path / "effect"
    with Shutdown() as shutdown:
        result, status, _ = ToolWork(
            FileWrite(path), tmp_path, shutdown=shutdown
        ).run_background(Cancellation(), tmp_path / "output")

    assert path.read_text() == "written"
    assert status == "success"
    assert result.details == {"path": str(path)}

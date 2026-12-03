import threading

from clive.output_artifacts import claim_output_writes
from clive.providers.http import Cancellation
from clive.session.background import BackgroundWork
from clive.tools.result import ToolResult
from clive.worker_thread import Shutdown


def test_background_result_survives_a_busy_output_reservation(tmp_path):
    started = threading.Event()
    release = threading.Event()
    completed = threading.Event()
    result = '{"result":"complete background result"}'

    def work(_cancel, _path):
        started.set()
        assert release.wait(3)
        return ToolResult(result), "success", 0.1

    with Shutdown() as shutdown:
        background = BackgroundWork(
            tmp_path,
            shutdown,
            shutdown_timeout_seconds=2,
            max_jobs=1,
            notify=lambda _name: completed.set(),
        )
        job = background.start(
            "primary", "mcp_status", work, cancellation=Cancellation()
        )
        assert started.wait(2)
        original = tmp_path / job["output_file"]
        with claim_output_writes((original,)):
            release.set()
            assert completed.wait(3)
        completed_job = background.completed_jobs()[0]

    assert completed_job["status"] == "success"
    assert completed_job["output_file"] != job["output_file"]
    assert (tmp_path / completed_job["output_file"]).read_text() == result
    assert original.read_bytes() == b""

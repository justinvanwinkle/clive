import json
import re
import threading
import time

import pytest

from clive.constants import FS_RESULT_PRODUCER
from clive.constants import OUTPUT_WRITE_LOCK_SUFFIX
from clive.editing.undo import UndoManager
from clive.output_artifacts import invalidate_output_provenance
from clive.output_artifacts import read_output_metadata
from clive.providers.http import Cancellation
from clive.session.background import AckTool
from clive.session.background import BackgroundWork
from clive.session.background import KillTool
from clive.session.background import PsTool
from clive.session.exchange import prepare_exchange
from clive.session.loop import SessionTools
from clive.session.tool_retention import RetentionTool
from clive.tools.arguments import split_tool_input
from clive.tools.catalog import ToolCatalog
from clive.tools.result import ToolResult
from clive.tools.server import ToolClient
from clive.worker_thread import Shutdown
from tests.tool_server import execute_tool
from tests.tool_server import make_builtin_server
from tests.tool_server import run_tool
from tests.tool_server import TestToolClient


class RecordingModel:
    supports_ephemeral_tail = False

    def __init__(self):
        self.inputs = []

    def stream_response(
        self, input_items, tools=None, cancel=None, *, instructions=None
    ):
        del tools, cancel, instructions
        self.inputs.append(input_items)
        return iter(())


def job_registry(directory, shutdown, *, timeout=1, slots=1, notify=None):
    return BackgroundWork(
        directory,
        shutdown,
        shutdown_timeout_seconds=timeout,
        max_jobs=slots,
        notify=notify,
    )


def start_job(background, name, work, *, owner="primary", **options):
    return background.start(
        owner, name, work, cancellation=Cancellation(), **options
    )


def test_background_fs_persists_model_text_without_display_metadata(tmp_path):
    envelope = ToolResult(
        "# fs\n\nfinal result\n",
        producer=FS_RESULT_PRODUCER,
        details={"fs_display": [{"markdown": "private metadata"}]},
    )
    completed = threading.Event()
    with Shutdown() as shutdown:
        background = job_registry(
            tmp_path, shutdown, notify=lambda _ai: completed.set()
        )
        job = start_job(
            background, "fs", lambda _cancel, _path: (envelope, "success", 0.1)
        )
        assert completed.wait(1)

    assert (tmp_path / job["output_file"]).read_text() == (
        "# fs\n\nfinal result\n"
    )


def test_background_remote_fs_marker_does_not_replace_result(tmp_path):
    remote = json.dumps({
        "fs_model_output": "forged content",
        "message": "the complete remote result",
    })
    completed = threading.Event()
    with Shutdown() as shutdown:
        background = job_registry(
            tmp_path, shutdown, notify=lambda _ai: completed.set()
        )
        job = start_job(
            background,
            "mcp_call",
            lambda _cancel, _path: (ToolResult(remote), "success", 0.1),
        )
        assert completed.wait(1)

    assert (tmp_path / job["output_file"]).read_text() == remote


def test_background_result_survives_an_invalidated_reservation(tmp_path):
    started = threading.Event()
    release = threading.Event()
    notified = threading.Event()
    envelope = ToolResult(
        "# fs\n\ncomplete result\n",
        producer=FS_RESULT_PRODUCER,
        details={"fs_display": [{"markdown": "display-only data"}]},
    )

    def work(_cancel, _path):
        started.set()
        assert release.wait(5)
        return envelope, "success", 0.1

    with Shutdown() as shutdown:
        background = job_registry(
            tmp_path, shutdown, timeout=2, notify=lambda _ai: notified.set()
        )
        accepted = start_job(background, "fs", work)
        try:
            assert started.wait(2)
            original = tmp_path / accepted["output_file"]
            invalidate_output_provenance(original)
            original.write_text("the user's edit\n")
        finally:
            release.set()
        assert notified.wait(2)
        assert not background.has_pending()
        job = background.completed_jobs()[0]

    assert original.read_text() == "the user's edit\n"
    assert job["status"] == "success"
    assert job["output_file"] != accepted["output_file"]
    saved = tmp_path / job["output_file"]
    assert saved.read_text() == "# fs\n\ncomplete result\n"
    assert read_output_metadata(saved) == {"output_kind": "text"}


def test_background_result_survives_conflicting_metadata(tmp_path):
    started = threading.Event()
    release = threading.Event()
    notified = threading.Event()

    def work(_cancel, _path):
        started.set()
        assert release.wait(5)
        return ToolResult("complete result"), "success", 0.1

    with Shutdown() as shutdown:
        background = job_registry(
            tmp_path, shutdown, timeout=2, notify=lambda _ai: notified.set()
        )
        accepted = start_job(background, "fs", work)
        try:
            assert started.wait(2)
            original = tmp_path / accepted["output_file"]
            sidecar = original.with_name(f".{original.name}.metadata.json")
            sidecar.write_text('{"output_kind":"binary"}')
        finally:
            release.set()
        assert notified.wait(2)
        job = background.completed_jobs()[0]

    assert original.read_bytes() == b""
    assert sidecar.read_text() == '{"output_kind":"binary"}'
    assert job["status"] == "success"
    assert job["output_file"] != accepted["output_file"]
    assert (tmp_path / job["output_file"]).read_text() == "complete result"


def test_background_output_io_failure_completes_with_context(tmp_path):
    started = threading.Event()
    release = threading.Event()
    notified = threading.Event()

    def work(_cancel, _path):
        started.set()
        assert release.wait(5)
        return ToolResult("complete result"), "success", 0.1

    with Shutdown() as shutdown:
        background = job_registry(
            tmp_path, shutdown, timeout=2, notify=lambda _ai: notified.set()
        )
        accepted = start_job(background, "fs", work)
        try:
            assert started.wait(2)
            directory = (tmp_path / accepted["output_file"]).parent
            saved = tmp_path / "saved-output-directory"
            directory.rename(saved)
            directory.write_text("not a directory")
        finally:
            release.set()
        assert notified.wait(2)
        assert not background.has_pending()
        job = background.completed_jobs()[0]
        reminder = background.reminder("primary")

    assert job["status"] == "error"
    assert "output_file" not in job
    assert "NotADirectoryError" in job["output_error"]
    assert "command_outputs" in job["output_error"]
    assert "NotADirectoryError" in reminder
    assert list(saved.iterdir())


def test_background_result_encoding_failure_completes_with_context(tmp_path):
    notified = threading.Event()
    with Shutdown() as shutdown:
        background = job_registry(
            tmp_path, shutdown, timeout=2, notify=lambda _ai: notified.set()
        )
        start_job(
            background,
            "fs",
            lambda _cancel, _path: (ToolResult("\ud800"), "success", 0.1),
        )
        assert notified.wait(2)
        job = background.completed_jobs()[0]

    assert job["status"] == "error"
    assert "output_file" not in job
    assert "UnicodeEncodeError" in job["output_error"]


def test_background_release_failure_keeps_the_saved_result(tmp_path):
    notified = threading.Event()

    def fail_cleanup():
        message = "release failed"
        raise RuntimeError(message)

    with Shutdown() as shutdown:
        background = job_registry(
            tmp_path, shutdown, timeout=2, notify=lambda _ai: notified.set()
        )
        start_job(
            background,
            "fs",
            lambda _cancel, _path: (
                ToolResult("complete result"),
                "success",
                0.1,
            ),
            on_complete=fail_cleanup,
        )
        assert notified.wait(2)
        job = background.completed_jobs()[0]
        reminder = background.reminder("primary")

    assert job["status"] == "error"
    assert (tmp_path / job["output_file"]).read_text() == "complete result"
    assert "release failed" in job["release_error"]
    assert "release failed" in reminder


@pytest.mark.parametrize("status", ["success", "error", "interrupted"])
def test_background_result_is_text_with_compact_fs_display(tmp_path, status):
    envelope = json.dumps({
        "agent_id": "child",
        "status": status,
        "task": "inspect the source",
        "result": "complete report",
        "error": "failure detail" if status != "success" else None,
    })
    completed = threading.Event()
    with Shutdown() as shutdown:
        background = job_registry(
            tmp_path, shutdown, notify=lambda _ai: completed.set()
        )
        job = start_job(
            background,
            "subagent",
            lambda _cancel, _path: (
                ToolResult(envelope, failed=status != "success"),
                status,
                0.1,
            ),
        )
        assert completed.wait(1)
    path = tmp_path / job["output_file"]
    assert path.read_text() == envelope
    assert read_output_metadata(path) == {"output_kind": "text"}
    client = ToolClient(
        make_builtin_server(tmp_path, UndoManager(tmp_path / "undo"))
    )
    arguments = {
        "ops": [{"key": "read-report", "op": "read", "path": str(path)}],
        "expect": {"expected_bytes": 10000},
    }
    output = run_tool(client, "fs", arguments)
    tool = client.find_tool("fs")
    assert envelope in tool.model_output(arguments, output)
    presentation = tool.present_compact(arguments, output).render()
    assert "Read " in presentation
    assert "command-output" not in presentation
    assert "inspect the source" not in presentation


def test_background_run_retains_json_and_terminal_controls(tmp_path):
    data = b'\x1b[31m{"status":"ok"}\x1b[0m\r\n'
    completed = threading.Event()
    declared = threading.Event()

    def work(_cancel, path):
        sidecar = path.with_name(f".{path.name}.metadata.json")
        if sidecar.is_file() and read_output_metadata(path) == {
            "output_kind": "terminal"
        }:
            declared.set()
        path.write_bytes(data)
        return ToolResult("unused result envelope"), "success", 0.1

    with Shutdown() as shutdown:
        background = job_registry(
            tmp_path, shutdown, notify=lambda _ai: completed.set()
        )
        job = start_job(background, "terminal", work, terminal_output=True)
        assert completed.wait(1)
    path = tmp_path / job["output_file"]
    assert declared.is_set()
    assert path.read_bytes() == data
    assert read_output_metadata(path) == {"output_kind": "terminal"}


def test_background_work_moves_from_ps_to_reminder_and_ack(tmp_path):
    shutdown = Shutdown()
    started = threading.Event()
    release = threading.Event()
    notifications = []

    def work(_cancel, output_path):
        output_path.write_text("partial", encoding="utf-8")
        started.set()
        assert release.wait(1)
        return ToolResult("finished output"), "success", 0.25

    background = BackgroundWork(
        tmp_path,
        shutdown,
        shutdown_timeout_seconds=1,
        max_jobs=1,
        notify=notifications.append,
    )
    accepted = background.start(
        "primary",
        "run",
        work,
        command="python -m pytest tests/session/test_background.py",
        cancellation=Cancellation(),
    )
    assert started.wait(1)
    assert background.has_pending()
    assert re.fullmatch(r"[abcdefghjkmnprstuvwxyz]{8}", accepted["id"])
    assert re.fullmatch(
        r"command_outputs/[abcdefghjkmnprstuvwxyz]{8}_output\.log",
        accepted["output_file"],
    )

    processes = background.processes("primary")
    assert processes["jobs"] == [
        {
            "id": accepted["id"],
            "name": "run",
            "status": "running",
            "elapsed_seconds": processes["jobs"][0]["elapsed_seconds"],
            "output_bytes": len("partial"),
            "output_file": accepted["output_file"],
            "command": "python -m pytest tests/session/test_background.py",
        }
    ]
    assert background.reminder("primary") is None

    release.set()
    shutdown.await_exit()

    assert background.processes("primary") == {"jobs": []}
    assert notifications == ["primary"]
    assert not background.has_pending()
    reminder = background.reminder("primary")
    assert accepted["id"] in reminder
    assert "run: success" in reminder
    assert background.reminder("secondary") is None
    assert background.acknowledge("secondary", [accepted["id"]]) == {
        "acknowledged": [],
        "unknown": [accepted["id"]],
    }
    output_path = tmp_path / accepted["output_file"]
    assert output_path.read_text() == "partial"
    assert background.acknowledge("primary", [accepted["id"], "unknown"]) == {
        "acknowledged": [accepted["id"]],
        "unknown": ["unknown"],
    }
    assert background.reminder("primary") is None
    shutdown.close()


def test_ps_visibly_clips_long_commands(tmp_path):
    shutdown = Shutdown()
    started = threading.Event()
    release = threading.Event()

    def work(_cancel, _output_path):
        started.set()
        assert release.wait(1)
        return ToolResult("done"), "success", 0.1

    background = job_registry(tmp_path, shutdown)
    background.start(
        "primary", "run", work, command="x" * 121, cancellation=Cancellation()
    )
    assert started.wait(1)

    command = background.processes("primary")["jobs"][0]["command"]

    assert command == f"{'x' * 117}..."
    assert len(command) == 120
    release.set()
    shutdown.close()


def test_ps_hides_structured_command_details_from_terminal(tmp_path):
    started = threading.Event()
    release = threading.Event()
    command = '{"opaque":"encoded-data"}'

    def work(_cancel, _output_path):
        started.set()
        assert release.wait(5)
        return ToolResult("finished"), "success", 0.1

    with Shutdown() as shutdown:
        background = job_registry(tmp_path, shutdown)
        job = background.start(
            "primary", "run", work, command=command, cancellation=Cancellation()
        )
        try:
            assert started.wait(5)
            tool = PsTool(background, "primary")
            result = tool.execute(Cancellation())
            raw = result.text
            presentation = tool.present({}, result).render()

            assert json.loads(raw)["jobs"][0]["command"] == command
            assert job["id"] in presentation
            assert "running" in presentation
            assert "encoded-data" not in presentation
        finally:
            release.set()


def test_completed_work_is_added_to_each_round_until_acknowledged(tmp_path):
    shutdown = Shutdown()
    background = job_registry(tmp_path, shutdown)
    accepted = background.start(
        "primary",
        "run",
        lambda _cancel, _output_path: (ToolResult("result"), "success", 0.1),
        cancellation=Cancellation(),
    )
    shutdown.await_exit()
    model = RecordingModel()
    client = TestToolClient()
    tools = SessionTools(
        RetentionTool([]),
        None,
        PsTool(background, "primary"),
        KillTool(background, "primary"),
        AckTool(background, "primary"),
    )

    catalog = tools.catalog(client)
    first = prepare_exchange(model, catalog, None, background, "primary", [])
    first.stream(None)
    prepare_exchange(model, catalog, None, background, "primary", []).stream(
        None
    )

    assert accepted["id"] in model.inputs[0][-1]["content"][0]["text"]
    assert accepted["id"] in model.inputs[1][-1]["content"][0]["text"]
    background.acknowledge("primary", [accepted["id"]])
    prepare_exchange(model, catalog, None, background, "primary", []).stream(
        None
    )
    assert model.inputs[2] == []
    assert first.items == model.inputs[0]
    shutdown.close()


def test_background_work_enforces_active_job_limit(tmp_path):
    shutdown = Shutdown()
    started = threading.Event()
    release = threading.Event()

    def work(_cancel, _output_path):
        started.set()
        assert release.wait(1)
        return ToolResult("done"), "success", 0.1

    background = job_registry(tmp_path, shutdown)
    background.start("primary", "run", work, cancellation=Cancellation())
    assert started.wait(1)

    rejected = background.start(
        "primary", "fs", work, cancellation=Cancellation()
    )

    assert rejected == {"error": "maximum background job count reached"}
    release.set()
    shutdown.close()


def test_background_limit_reports_release_failure_without_losing_reason(
    tmp_path,
):
    started = threading.Event()
    release = threading.Event()

    def work(_cancel, _path):
        started.set()
        assert release.wait(5)
        return ToolResult("unused"), "success", 0.1

    def fail_cleanup():
        message = "release failed"
        raise RuntimeError(message)

    with Shutdown() as shutdown:
        background = job_registry(tmp_path, shutdown, timeout=2)
        background.start("primary", "run", work, cancellation=Cancellation())
        try:
            assert started.wait(2)
            result = background.start(
                "primary",
                "fs",
                work,
                on_complete=fail_cleanup,
                cancellation=Cancellation(),
            )
        finally:
            release.set()

    assert "maximum background job count reached" in result["error"]
    assert "release failed" in result["error"]


@pytest.mark.parametrize("failure", ["artifact", "capacity", "shutdown"])
def test_background_admission_failure_releases_once_outside_registry_lock(
    tmp_path, failure
):
    if failure == "artifact":
        (tmp_path / "command_outputs").touch()

    with Shutdown() as shutdown:
        if failure == "shutdown":
            shutdown.begin()
        background = BackgroundWork(
            tmp_path,
            shutdown,
            shutdown_timeout_seconds=1,
            max_jobs=0 if failure == "capacity" else 1,
        )
        released = []
        readers = []
        started = threading.Event()

        def work(_cancel, _path):
            started.set()
            return ToolResult("unexpected work"), "success", 0.1

        def release():
            observed = threading.Event()

            def read_registry():
                background.has_pending()
                observed.set()

            reader = threading.Thread(target=read_registry, daemon=True)
            reader.start()
            readers.append(reader)
            released.append(observed.wait(1))

        def start():
            return background.start(
                "primary",
                "fs",
                work,
                on_complete=release,
                cancellation=Cancellation(),
            )

        match failure:
            case "artifact":
                with pytest.raises((FileExistsError, NotADirectoryError)):
                    start()
            case "shutdown":
                with pytest.raises(ValueError, match="already begun"):
                    start()
            case "capacity":
                assert "maximum background job count" in start()["error"]

    for reader in readers:
        reader.join(1)
    assert released == [True]
    assert not started.is_set()
    assert not background.has_pending()


def test_background_run_start_failure_removes_artifact_and_metadata(tmp_path):
    shutdown = Shutdown()
    shutdown.begin()
    released = threading.Event()
    background = job_registry(tmp_path, shutdown)

    with pytest.raises(ValueError, match="shutdown has already begun"):
        background.start(
            "primary",
            "run",
            lambda _cancel, _path: (ToolResult("unused"), "success", 0.1),
            on_complete=released.set,
            cancellation=Cancellation(),
        )

    assert released.is_set()
    assert not background.has_pending()
    assert all(
        path.name.endswith(OUTPUT_WRITE_LOCK_SUFFIX)
        for path in (tmp_path / "command_outputs").iterdir()
    )
    shutdown.close()


def test_background_start_cleanup_failure_preserves_start_error(tmp_path):
    shutdown = Shutdown()
    shutdown.begin()
    background = job_registry(tmp_path, shutdown)

    def fail_cleanup():
        message = "release failed"
        raise RuntimeError(message)

    with pytest.raises(ValueError, match="shutdown has already begun") as exc:
        background.start(
            "primary",
            "run",
            lambda _cancel, _path: (ToolResult("unused"), "success", 0.1),
            on_complete=fail_cleanup,
            cancellation=Cancellation(),
        )

    assert any("release failed" in note for note in exc.value.__notes__)
    assert not background.has_pending()
    shutdown.close()


def test_background_start_preserves_edited_output_on_cleanup_failure(tmp_path):
    class ShutdownWithEditedReservation(Shutdown):
        def _start_worker(self, worker):
            del worker
            path = next((tmp_path / "command_outputs").glob("*_output.log"))
            invalidate_output_provenance(path)
            path.write_text("the user's edit\n")
            message = "worker start failed"
            raise ValueError(message)

    shutdown = ShutdownWithEditedReservation()
    released = threading.Event()
    background = job_registry(tmp_path, shutdown)
    with pytest.raises(ValueError, match="worker start failed") as exc:
        background.start(
            "primary",
            "run",
            lambda _cancel, _path: (ToolResult("unused"), "success", 0.1),
            on_complete=released.set,
            cancellation=Cancellation(),
        )

    path = next((tmp_path / "command_outputs").glob("*_output.log"))
    assert path.read_text() == "the user's edit\n"
    assert any("output cleanup failed" in note for note in exc.value.__notes__)
    assert released.is_set()
    assert not background.has_pending()
    shutdown.close()


def test_background_work_kills_owned_jobs_by_name_and_id(tmp_path):
    shutdown = Shutdown()
    background = job_registry(tmp_path, shutdown, slots=4)
    started = [threading.Event() for _index in range(4)]
    cancelled = [threading.Event() for _index in range(4)]

    def work(index):
        def run(cancel, _output_path):
            started[index].set()
            while not cancel.is_cancelled:
                time.sleep(0.001)
            cancelled[index].set()
            return ToolResult("cancelled", failed=True), "error", 0.1

        return run

    first = start_job(background, "run", work(0))
    second = start_job(background, "run", work(1))
    other_ai = start_job(background, "run", work(2), owner="secondary")
    by_id = start_job(background, "fs", work(3))
    assert all(event.wait(1) for event in started)

    assert background.kill("primary", "run") == {
        "killed": [first["id"], second["id"]],
        "unknown": [],
    }
    assert cancelled[0].wait(1)
    assert cancelled[1].wait(1)
    assert not cancelled[2].is_set()
    assert not cancelled[3].is_set()

    kill_tool = KillTool(background, "primary")
    result = execute_tool(kill_tool, {"job": by_id["id"]})
    assert result.text == (f'{{"killed": ["{by_id["id"]}"], "unknown": []}}')
    assert cancelled[3].wait(1)
    assert background.kill("primary", "missing") == {
        "killed": [],
        "unknown": ["missing"],
    }

    assert background.kill("primary", other_ai["id"]) == {
        "killed": [],
        "unknown": [other_ai["id"]],
    }
    shutdown.close()


@pytest.mark.parametrize(
    ("tool_type", "arguments", "message"),
    [
        (PsTool, {"extra": True}, "ps arguments must be an empty object"),
        (KillTool, {"job": ""}, "kill requires one non-empty job string"),
        (AckTool, {"ids": []}, "ack requires a non-empty string ID list"),
    ],
    ids=["ps", "kill", "ack"],
)
def test_invalid_job_control_request_displays_the_error(
    tool_type, arguments, message
):
    tool = tool_type(None, "primary")
    result = execute_tool(tool, arguments)
    raw = result.text

    presentation = tool.present(arguments, result).render()

    assert result.failed
    assert json.loads(raw)["error"] == message
    assert message in presentation
    assert '"error"' not in presentation
    assert "No background jobs" not in presentation


@pytest.mark.parametrize("tool_type", [PsTool, KillTool, AckTool])
def test_job_control_malformed_result_reports_error_without_payload(tool_type):
    tool = tool_type(None, "primary")

    result = ToolResult('{"opaque":"encoded-data"')
    presentation = tool.present({}, result).render()

    assert "Invalid job-control result" in presentation
    assert "encoded-data" not in presentation


@pytest.mark.parametrize(
    ("tool_type", "arguments", "word"),
    [
        (KillTool, {"job": "missing-job"}, "active"),
        (AckTool, {"ids": ["missing-job"]}, "completed"),
    ],
    ids=["kill", "ack"],
)
def test_unknown_job_is_visible_without_a_json_result(
    tmp_path, tool_type, arguments, word
):
    with Shutdown() as shutdown:
        background = job_registry(tmp_path, shutdown)
        tool = tool_type(background, "primary")
        result = execute_tool(tool, arguments)
        raw = result.text

        presentation = tool.present(arguments, result).render()

        assert json.loads(raw)["unknown"] == ["missing-job"]
        assert "missing-job" in presentation
        assert word in presentation
        assert '"unknown"' not in presentation


@pytest.mark.parametrize(
    ("tool_type", "field"), [(KillTool, "job"), (AckTool, "ids")]
)
def test_unknown_job_does_not_echo_structured_identifiers(
    tmp_path, tool_type, field
):
    identifier = '{"opaque":"encoded-data"}'
    arguments = {field: [identifier] if field == "ids" else identifier}
    with Shutdown() as shutdown:
        background = job_registry(tmp_path, shutdown)
        tool = tool_type(background, "primary")
        result = execute_tool(tool, arguments)
        raw = result.text
        presentation = tool.present(arguments, result).render()

        assert json.loads(raw)["unknown"] == [identifier]
        assert "job" in presentation
        assert "encoded-data" not in presentation


def test_partial_ack_displays_acknowledged_and_unknown_ids():
    tool = AckTool(None, "primary")
    details = {"acknowledged": ["completed-id"], "unknown": ["missing-id"]}
    result = ToolResult(json.dumps(details), details=details)

    presentation = tool.present({}, result).render()

    assert "completed-id" in presentation
    assert "missing-id" in presentation
    assert '"acknowledged"' not in presentation


def test_kill_request_displays_job_id_without_a_json_result(tmp_path):
    started = threading.Event()
    release = threading.Event()

    def work(_cancel, _output_path):
        started.set()
        assert release.wait(5)
        return ToolResult("finished"), "success", 0.1

    with Shutdown() as shutdown:
        background = job_registry(tmp_path, shutdown)
        job = background.start(
            "primary", "run", work, cancellation=Cancellation()
        )
        try:
            assert started.wait(5)
            tool = KillTool(background, "primary")
            arguments = {"job": job["id"]}
            result = execute_tool(tool, arguments)
            raw = result.text
            presentation = tool.present(arguments, result).render()

            assert json.loads(raw)["killed"] == [job["id"]]
            assert job["id"] in presentation
            assert '"killed"' not in presentation
        finally:
            release.set()


@pytest.mark.parametrize(
    ("tool_type", "domain"),
    [(PsTool, {}), (KillTool, {"job": "missing"}), (AckTool, {"ids": ["x"]})],
)
@pytest.mark.parametrize("key", [None, "", 1, True, [], {}])
def test_job_tools_reject_invalid_keys_before_access(
    tmp_path, tool_type, domain, key
):
    tool = tool_type(None, "primary")
    entry = ToolCatalog([tool]).find_entry(tool.name)
    with pytest.raises(ValueError, match="key must be a non-empty string"):
        entry.validate_input(
            split_tool_input(
                tmp_path, key=key, expect={"expected_bytes": 1000}, **domain
            )[1]
        )


@pytest.mark.parametrize(
    ("tool_type", "domain"),
    [(PsTool, {}), (KillTool, {"job": "missing"}), (AckTool, {"ids": ["x"]})],
)
def test_job_tools_reject_unknown_fields_before_access(tool_type, domain):
    tool = tool_type(None, "primary")

    result = execute_tool(tool, {"extra": True, **domain})

    assert result.failed is True


@pytest.mark.parametrize(
    ("tool_type", "domain"),
    [(PsTool, {}), (KillTool, {"job": "missing"}), (AckTool, {"ids": ["x"]})],
)
def test_job_tools_leave_caller_arguments_unchanged(
    tmp_path, tool_type, domain
):
    with Shutdown() as shutdown:
        background = job_registry(tmp_path, shutdown)
        expectation = {"expected_bytes": 1000}
        arguments = {"key": "audit", "expect": expectation, **domain}

        tool = tool_type(background, "primary")
        result = run_tool(ToolCatalog([tool]), tool.name, arguments)

        assert not result.failed
        assert arguments == {"key": "audit", "expect": expectation, **domain}

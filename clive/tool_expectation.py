import logging
import threading
from pathlib import Path
from typing import override

from clive.constants import COMMAND_OUTPUT_DIRECTORY
from clive.constants import EXECUTION_FAILURE_FIELD
from clive.constants import EXPECTATION_BYTE_TOLERANCE
from clive.constants import EXPECTATION_LINE_TOLERANCE
from clive.constants import EXPECTATION_TIME_TOLERANCE
from clive.constants import OUTPUT_DISPLAY_FIELD
from clive.constants import OUTPUT_DISPLAY_REFERENCE
from clive.constants import OUTPUT_KIND_BINARY
from clive.constants import OUTPUT_KIND_FIELD
from clive.constants import OUTPUT_KIND_TERMINAL
from clive.constants import OUTPUT_KIND_TEXT
from clive.constants import OUTPUT_KIND_UNKNOWN
from clive.constants import REJECTED_TOOL_RESULT_KEY
from clive.constants import REJECTION_RESULT_PRODUCER
from clive.constants import RUN_EXPECT_DESCRIPTION
from clive.constants import TOOL_EXPECT_DESCRIPTION
from clive.output_artifacts import capture_output
from clive.output_artifacts import existing_output_path
from clive.output_artifacts import record_output
from clive.tools.failure import schema_problems
from clive.tools.result import ToolResult
from clive.tools.shell import truncation_marker
from clive.tools.tool import tool_failure_summary
from clive.worker_thread import WorkerThread

log = logging.getLogger(__name__)


def expectation_schema():
    return {
        "type": "object",
        "description": TOOL_EXPECT_DESCRIPTION,
        "properties": {
            "expected_lines": {"type": "integer", "minimum": 0},
            "expected_bytes": {"type": "integer", "minimum": 0},
            "expected_time": {"type": "number", "minimum": 0},
        },
        "minProperties": 1,
        "additionalProperties": False,
    }


def run_expectation_schema():
    schema = expectation_schema()
    schema["description"] = RUN_EXPECT_DESCRIPTION
    schema["required"] = ["expected_bytes", "expected_time"]
    return schema


def valid_expectation(expectation, schema=None):
    if schema is None:
        schema = expectation_schema()
    return not schema_problems(expectation, schema)


class ToolDeadlineWorker(WorkerThread):
    """Cancel one tool call once its allowed time is exceeded.

    Nothing waits for this worker. `stop()` ends the wait its body is
    sleeping in, and a stopped deadline has already decided not to
    cancel, so closing it needs no bounded wait of its own.
    """

    def __init__(self, shutdown, allowed_seconds, expired, cancellation):
        # Nothing waits for this worker: close() returns immediately and
        # it declares no dependencies, so no bound is ever consumed.
        super().__init__("tool-deadline", shutdown, shutdown_timeout_seconds=0)
        self._allowed_seconds = allowed_seconds
        self._expired = expired
        self._cancellation = cancellation
        self._deadline_lock = threading.Lock()

    @override
    def work(self):
        if self.sleep(self._allowed_seconds):
            return
        with self._deadline_lock:
            # The call can finish while this thread is waking. A deadline
            # that loses that race must not cancel whatever its caller
            # does with this cancellation next.
            if self.is_stop_requested():
                return
            self._expired.set()
            self._cancellation.cancel()

    @override
    def prepare_stop(self):
        # The stop signal is already set when this hook runs. Taking the
        # lock makes disarming wait for a cancellation already in flight,
        # so a caller that reads `expired` and then resets its
        # cancellation cannot have that reset undone afterwards.
        with self._deadline_lock:
            pass

    @override
    def close(self):
        """Return without waiting: stopping already ended the wait."""


class ToolDeadline:
    """Bound one tool call by the time its caller said to expect."""

    def __init__(self, expectation, cancellation, shutdown):
        self._cancellation = cancellation
        self._shutdown = shutdown
        expected = expectation.get("expected_time")
        if expected is None:
            self._allowed = None
        else:
            self._allowed = _allowed(expected, EXPECTATION_TIME_TOLERANCE)
        self._expired = threading.Event()
        self._worker = None

    @property
    def expired(self):
        return self._expired.is_set()

    def __enter__(self):
        if self._allowed is None:
            return self
        worker = ToolDeadlineWorker(
            self._shutdown, self._allowed, self._expired, self._cancellation
        )
        try:
            worker.start()
        except ValueError:
            # Shutdown has begun, so whatever this call blocks in is
            # already being cancelled by the session's own scope.
            log.debug("tool deadline not armed: shutdown has begun")
            return self
        self._worker = worker
        return self

    def __exit__(self, error_type, error, traceback):
        if self._worker is not None:
            self._worker.stop()


def evaluate_result(
    expectation, result, session_directory, *, elapsed_seconds, deadline_expired
):
    if not expectation:
        return result
    output_path = existing_output_path(session_directory, result.artifact_path)
    if output_path is not None:
        capture = capture_output(output_path)
        data = capture.data
        assert data is not None
    else:
        data = result.text.encode("utf-8")
    actual = {
        "lines": _line_count(data),
        "bytes": len(data),
        "time": elapsed_seconds,
    }
    exceeded = _exceeded(expectation, actual, deadline_expired)
    if not exceeded:
        if output_path is not None:
            return _include_artifact(result, output_path, capture)
        return result

    actual["time"] = round(elapsed_seconds, 3)
    if output_path is None:
        published = record_output(
            session_directory, data, kind=OUTPUT_KIND_TEXT
        )
        output_path = Path(published["output_path"])
    relative = Path(COMMAND_OUTPUT_DIRECTORY) / output_path.name
    rejection = {
        "exceeded": exceeded,
        "expected": expectation,
        "actual": actual,
        "output_file": str(relative),
    }
    failure_summary = tool_failure_summary(result)
    if failure_summary is not None:
        execution_failure = {"summary": failure_summary}
        if result.exit_code is not None:
            execution_failure["exit_code"] = result.exit_code
        rejection[EXECUTION_FAILURE_FIELD] = execution_failure
    details = {REJECTED_TOOL_RESULT_KEY: rejection}
    return ToolResult.from_details(
        details,
        failed=True,
        artifact_path=str(output_path),
        producer=REJECTION_RESULT_PRODUCER,
        failure_summary=failure_summary,
        exit_code=result.exit_code,
        durable=result.durable,
    )


def _exceeded(expectation, actual, deadline_expired):
    exceeded = []
    dimensions = (
        ("expected_lines", "lines", EXPECTATION_LINE_TOLERANCE),
        ("expected_bytes", "bytes", EXPECTATION_BYTE_TOLERANCE),
        ("expected_time", "time", EXPECTATION_TIME_TOLERANCE),
    )
    for expected_name, actual_name, tolerance in dimensions:
        expected = expectation.get(expected_name)
        if expected is None:
            continue
        if actual[actual_name] > _allowed(expected, tolerance):
            exceeded.append(expected_name)
    if deadline_expired and "expected_time" not in exceeded:
        exceeded.append("expected_time")
    return exceeded


def _allowed(expected, tolerance):
    return expected + max(expected, tolerance)


def _line_count(data):
    if not data:
        return 0
    return data.count(b"\n") + (not data.endswith(b"\n"))


def _include_artifact(result, path, capture):
    details = result.details
    if details is None:
        message = f"tool result for {path} has no artifact details"
        raise ValueError(message)
    if details.get(OUTPUT_DISPLAY_FIELD) == OUTPUT_DISPLAY_REFERENCE:
        return result

    details = dict(details)
    data = capture.data
    assert data is not None
    metadata = capture.metadata
    kind = metadata[OUTPUT_KIND_FIELD]
    if kind != OUTPUT_KIND_TERMINAL:
        details.update(metadata)
    if kind in (OUTPUT_KIND_BINARY, OUTPUT_KIND_UNKNOWN):
        details["bytes"] = len(data)
        details[OUTPUT_DISPLAY_FIELD] = OUTPUT_DISPLAY_REFERENCE

    include_text = kind != OUTPUT_KIND_BINARY and (
        kind != OUTPUT_KIND_UNKNOWN or "output" not in details
    )
    if include_text:
        try:
            output, truncated = _artifact_text(
                data, details.get("max_output_bytes"), kind
            )
        except UnicodeDecodeError:
            if kind != OUTPUT_KIND_UNKNOWN:
                raise
            details.setdefault("hint", "Output bytes remain in the artifact.")
        else:
            details["output"] = output
            if truncated:
                details["truncated"] = True

    if details.get("truncated"):
        return result._replace(
            text_override=None,
            details=details,
            model_content=None,
            read_baselines=(),
        )
    return result._replace(text_override=None, details=details)


def _artifact_text(data, maximum_bytes, kind):
    decoded = None
    if kind == OUTPUT_KIND_UNKNOWN:
        # A readable prefix does not establish that unknown bytes are text.
        decoded = data.decode("utf-8")
    if maximum_bytes is not None and 0 <= maximum_bytes < len(data):
        prefix = data[:maximum_bytes].decode("utf-8", errors="replace")
        return prefix + truncation_marker(maximum_bytes), True
    if decoded is not None:
        return decoded, False
    errors = "replace" if kind == OUTPUT_KIND_TERMINAL else "strict"
    return data.decode("utf-8", errors=errors), False

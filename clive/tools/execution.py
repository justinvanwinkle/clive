import logging
import time

from clive.directory_leases import DirectoryLease
from clive.providers.http import RequestCancelled
from clive.tool_expectation import evaluate_result
from clive.tool_expectation import ToolDeadline
from clive.tools.failure import describe_failure
from clive.tools.result import ToolResult

log = logging.getLogger(__name__)


class ToolWork:
    """Execute one bound tool; the scheduler owns its admission and lease."""

    def __init__(
        self,
        operation,
        directory,
        *,
        shutdown,
        cwd=None,
        expectation=None,
        output_filter=None,
        result_filter=None,
        failure_context=None,
    ):
        self._operation = operation
        self._directory = directory
        self._shutdown = shutdown
        self._cwd = cwd
        self._expectation = expectation
        self._output_filter = output_filter
        self._result_filter = result_filter
        self._failure_context = failure_context

    def acquire_directory(self):
        if self._cwd is None or not self._operation.workspace_access:
            return None
        return DirectoryLease(self._directory, self._cwd)

    def run_background(self, cancel, output_path):
        if cancel.is_cancelled:
            return ToolResult.error("tool call interrupted"), "interrupted", 0.0
        return self.run(cancel, output_path)

    def run(self, cancel, output_path=None):
        expectation = self._expectation
        deadline = ToolDeadline(expectation or {}, cancel, self._shutdown)
        started_ns = time.monotonic_ns()
        with deadline:
            output = self._execute(cancel, output_path)
        if self._operation.discard_on_cancel and cancel.is_cancelled:
            output = ToolResult.error("tool call interrupted")
        elapsed = (time.monotonic_ns() - started_ns) / 1_000_000_000
        output = evaluate_result(
            expectation,
            output,
            self._directory,
            elapsed_seconds=elapsed,
            deadline_expired=deadline.expired,
        )
        if deadline.expired:
            status = "timeout"
        else:
            status = "error" if output.failed else "success"
        if status != "success" and self._failure_context is not None:
            definition, arguments = self._failure_context
            output = output._replace(
                text_override=describe_failure(
                    definition, arguments, output.text
                )
            )
        return output, status, elapsed

    def _execute(self, cancel, output_path):
        if self._operation.discard_on_cancel and cancel.is_cancelled:
            return ToolResult.error("tool call interrupted")
        try:
            output = self._operation.execute(cancel, output_path)
            return self._apply_filter(output, cancel)
        except RequestCancelled:
            return ToolResult.error("tool call interrupted")
        except Exception as error:
            log.exception("tool call failed name=%s", self._operation.name)
            return ToolResult.error(f"tool call failed: {error}")

    def _apply_filter(self, result, cancel):
        if self._output_filter is None or result.failed:
            return result
        if self._result_filter is None:
            return ToolResult.error("tool result filtering is unavailable")
        field, expression = self._output_filter
        cwd = self._operation.result_filter_directory(self._cwd)
        return self._result_filter.apply(
            result, field, expression, cancel, cwd=cwd
        )

import io
import time
from pathlib import Path

from clive.constants import FILTER_RESULT_PRODUCER
from clive.constants import OUTPUT_DISPLAY_FIELD
from clive.constants import OUTPUT_DISPLAY_REFERENCE
from clive.constants import OUTPUT_KIND_TEXT
from clive.constants import RESULT_PRODUCER_FIELD
from clive.constants import RIPGREP_FILTER_FIELD
from clive.output_artifacts import existing_output_path
from clive.output_artifacts import new_output_path
from clive.output_artifacts import stream_text_output
from clive.output_artifacts import write_output
from clive.tools.json_query import query_command
from clive.tools.process import record_process
from clive.tools.result import ToolResult
from clive.tools.tool import displayed_command
from clive.tools.tool import resolve_cwd
from clive.tools.tool import safe_display_text


class ToolResultFilter:
    def __init__(
        self,
        root,
        output_directory,
        *,
        json_query_command,
        json_query_timeout_seconds,
        max_json_query_output_bytes,
        ripgrep_command,
        ripgrep_timeout_seconds,
        max_ripgrep_output_bytes,
    ):
        self._root = Path(root)
        self._output_directory = Path(output_directory)
        self._json_query_command = json_query_command
        self._json_query_timeout_seconds = json_query_timeout_seconds
        self._max_json_query_output_bytes = max_json_query_output_bytes
        self._ripgrep_command = ripgrep_command
        self._ripgrep_timeout_seconds = ripgrep_timeout_seconds
        self._max_ripgrep_output_bytes = max_ripgrep_output_bytes

    def apply(self, source, filter_name, filter_text, cancel, *, cwd=None):
        root = resolve_cwd(self._root, cwd)
        source_path = existing_output_path(
            self._output_directory, source.artifact_path
        )
        native = source_path is not None and source.native
        reference_only = (
            source_path is not None
            and source.details is not None
            and source.details.get(OUTPUT_DISPLAY_FIELD)
            == OUTPUT_DISPLAY_REFERENCE
        )
        if reference_only:
            presentation = {OUTPUT_DISPLAY_FIELD: OUTPUT_DISPLAY_REFERENCE}
        else:
            presentation = {}
        presentation[RESULT_PRODUCER_FIELD] = FILTER_RESULT_PRODUCER
        if source_path is None:
            try:
                source_path = new_output_path(self._output_directory)
                write_output(
                    source_path,
                    source.text.encode("utf-8"),
                    kind=OUTPUT_KIND_TEXT,
                )
            except (OSError, ValueError) as error:
                result = {
                    "status": "error",
                    "reason": f"could not preserve unfiltered result: {error}",
                    "unfiltered_result": source.text,
                    **presentation,
                }
                return _filter_result(result)
        try:
            command, timeout_seconds, max_output_bytes = self._command(
                filter_name, filter_text, source_path
            )
        except (OSError, RuntimeError) as error:
            result = {
                "status": "error",
                "reason": str(error),
                "raw_output_path": str(source_path),
                **presentation,
            }
            return _filter_result(result)
        output_path = new_output_path(self._output_directory)
        diagnostic = None
        try:
            with stream_text_output(output_path):
                result, diagnostic = self._run(
                    command,
                    output_path,
                    timeout_seconds,
                    max_output_bytes,
                    cancel,
                    no_matches_ok=filter_name == RIPGREP_FILTER_FIELD,
                    root=root,
                )
        except (OSError, ValueError) as error:
            result = {
                "status": "error",
                "reason": str(error),
                "output_path": str(output_path),
            }
        result["raw_output_path"] = str(source_path)
        result.update(presentation)
        if reference_only:
            try:
                result["bytes"] = output_path.stat().st_size
            except OSError as error:
                reason = result.get("reason")
                prefix = f"{reason}; " if reason else ""
                result["status"] = "error"
                result["reason"] = (
                    f"{prefix}filtered output unavailable: {error}"
                )
        return _filter_result(result, native=native, diagnostic=diagnostic)

    def _command(self, filter_name, filter_text, source_path):
        if filter_name == RIPGREP_FILTER_FIELD:
            return (
                [
                    *self._ripgrep_command(),
                    "--color",
                    "never",
                    "--no-filename",
                    "--",
                    filter_text,
                    str(source_path),
                ],
                self._ripgrep_timeout_seconds,
                self._max_ripgrep_output_bytes,
            )
        return (
            query_command(
                self._json_query_command(), filter_text, str(source_path)
            ),
            self._json_query_timeout_seconds,
            self._max_json_query_output_bytes,
        )

    def _run(
        self,
        command,
        output_path,
        timeout_seconds,
        max_output_bytes,
        cancel,
        *,
        no_matches_ok,
        root,
    ):
        started_ns = time.monotonic_ns()
        try:
            outcome, output_bytes, first_line = record_process(
                command,
                root,
                output_path,
                timeout_seconds=timeout_seconds,
                cancel=cancel,
            )
        except OSError as error:
            return {
                "status": "error",
                "reason": str(error),
                "output_path": str(output_path),
            }, None
        diagnostic = None
        if len(first_line) <= io.DEFAULT_BUFFER_SIZE:
            try:
                text = first_line.decode("utf-8")
            except UnicodeDecodeError:
                pass
            else:
                diagnostic = safe_display_text(text, "") or None
        elapsed_ms = (time.monotonic_ns() - started_ns) // 1_000_000
        result = {
            "command": displayed_command(command),
            "exit_code": outcome.exit_code,
            "elapsed_ms": elapsed_ms,
            "output_path": str(output_path),
            "cwd": str(root),
        }
        if outcome.timed_out:
            return {
                **result,
                "status": "timeout",
                "reason": f"filter exceeded {timeout_seconds} seconds",
            }, diagnostic
        if cancel.is_cancelled:
            return {**result, "status": "interrupted"}, diagnostic
        if output_bytes > max_output_bytes:
            return {
                **result,
                "status": "error",
                "reason": (f"filtered output exceeds {max_output_bytes} bytes"),
            }, diagnostic
        succeeded = outcome.exit_code == 0 or (
            no_matches_ok and outcome.exit_code == 1
        )
        if succeeded:
            return {**result, "status": "ok"}, None
        return {**result, "status": "failed"}, diagnostic


def _filter_result(details, *, native=False, diagnostic=None):
    return ToolResult.from_details(
        details,
        failed=details["status"] != "ok",
        artifact_path=details.get("output_path"),
        native=native,
        failure_summary=diagnostic,
        producer=FILTER_RESULT_PRODUCER,
    )

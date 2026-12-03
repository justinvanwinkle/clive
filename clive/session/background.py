import errno
import logging
import threading
import time
from pathlib import Path
from xml.sax.saxutils import escape

from clive.constants import ACK_TOOL_NAME
from clive.constants import KILL_TOOL_NAME
from clive.constants import OUTPUT_KIND_TEXT
from clive.constants import PS_COMMAND_DISPLAY_LIMIT
from clive.constants import PS_TOOL_NAME
from clive.ids import random_id
from clive.output_artifacts import declare_terminal_output
from clive.output_artifacts import new_output_path
from clive.output_artifacts import record_output
from clive.output_artifacts import remove_output
from clive.output_artifacts import write_output
from clive.session.rendering import job_table_lines
from clive.tools.result import ToolResult
from clive.tools.tool import ResultPresentation
from clive.tools.tool import safe_display_text
from clive.tools.tool import SessionControlTool
from clive.worker_thread import WorkerThread

log = logging.getLogger(__name__)


class BackgroundJobWorker(WorkerThread):
    def __init__(
        self,
        job,
        work,
        owner,
        shutdown,
        *,
        shutdown_timeout_seconds,
        cancellation,
        terminal_output,
        on_complete=None,
    ):
        super().__init__(
            f"background-{job['id']}",
            shutdown,
            shutdown_timeout_seconds=shutdown_timeout_seconds,
        )
        self._job = job
        self._work = work
        self._owner = owner
        self._output = None
        self._cancellation = cancellation
        self._terminal_output = terminal_output
        self._on_complete = on_complete

    @property
    def job(self):
        return self._job

    def interrupt_work(self):
        self._cancellation.cancel()

    def work(self):
        self._output = self._work(self._cancellation, self._job["output_path"])

    def released(self):
        failure = self.failure()
        if failure is None and self._output is not None:
            result, status, elapsed_seconds = self._output
            if status not in {"interrupted", "timeout"}:
                status = "error" if result.failed else "success"
        else:
            if failure is None:
                failure = RuntimeError("background tool produced no result")
            result = ToolResult.error(f"tool call failed: {failure}")
            status = "error"
            elapsed_seconds = time.monotonic() - self._job["started"]
        output_path = None
        output_error = None
        if not self._terminal_output:
            output_path, output_error = self._publish(result)
            if output_error is not None:
                status = "error"
        release_error = None
        if self._on_complete is not None:
            try:
                self._on_complete()
            except Exception as error:
                status = "error"
                release_error = _error_message(
                    "background resource release failed", error
                )
                log.exception(
                    "background resource release failed id=%s", self._job["id"]
                )
        self._owner.complete(
            self._job,
            status,
            elapsed_seconds,
            output_path=output_path,
            output_error=output_error,
            release_error=release_error,
        )

    def _publish(self, result):
        job_id = self._job["id"]
        action = "background result could not be prepared"
        try:
            content = result.text.encode("utf-8")
            action = "background result could not be saved"
            try:
                write_output(
                    self._job["output_path"], content, kind=OUTPUT_KIND_TEXT
                )
            except Exception as error:
                if not (
                    isinstance(error, (ValueError, FileExistsError))
                    or (
                        isinstance(error, OSError)
                        and error.errno == errno.EBUSY
                    )
                ):
                    raise
                action += f" after reservation conflict ({error})"
                path = self._owner.store_replacement(content)
                log.warning(
                    "background output reservation changed id=%s; "
                    "saved replacement=%s",
                    job_id,
                    path,
                )
                return path, None
        except Exception as error:
            log.exception("%s id=%s", action, job_id)
            return None, _error_message(action, error)
        return None, None


class BackgroundWork:
    def __init__(
        self,
        session_directory,
        shutdown,
        *,
        shutdown_timeout_seconds,
        max_jobs,
        notify=None,
    ):
        self._session_directory = Path(session_directory).resolve()
        self._shutdown = shutdown
        self._shutdown_timeout_seconds = shutdown_timeout_seconds
        self._max_jobs = max_jobs
        self._notify = notify
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)
        self._active = {}
        self._completed = {}

    def start(
        self,
        ai_name,
        name,
        work,
        *,
        command="",
        cancellation,
        on_complete=None,
        cwd=None,
        terminal_output=False,
    ):
        """Take ownership of `on_complete`, even if admission fails.

        Only a successfully started worker takes over the callback. Call it
        without holding the registry lock so it can consult the registry.
        """
        try:
            with self._lock:
                if len(self._active) < self._max_jobs:
                    return self._start_locked(
                        ai_name,
                        name,
                        work,
                        command=command,
                        cancellation=cancellation,
                        on_complete=on_complete,
                        cwd=cwd,
                        terminal_output=terminal_output,
                    )
        except BaseException as error:
            _release_after_failed_start(on_complete, error)
            raise

        reason = "maximum background job count reached"
        if on_complete is not None:
            try:
                on_complete()
            except Exception as error:
                reason += "; " + _error_message(
                    "background resource release failed", error
                )
                log.exception(
                    "background resource release failed after rejection"
                )
        return {"error": reason}

    def _start_locked(
        self,
        ai_name,
        name,
        work,
        *,
        command,
        cancellation,
        on_complete,
        cwd,
        terminal_output,
    ):
        job_id = self._new_job_id()
        output_path = new_output_path(self._session_directory)
        try:
            if terminal_output:
                declare_terminal_output(output_path)
            job = {
                "id": job_id,
                "ai_name": ai_name,
                "name": name,
                "command": command,
                "started": time.monotonic(),
                "output_path": output_path,
            }
            result = {
                "id": job_id,
                "name": name,
                "status": "running",
                "output_file": self._display_path(output_path),
            }
            if cwd is not None:
                job["cwd"] = cwd
                result["cwd"] = cwd
            worker = BackgroundJobWorker(
                job,
                work,
                self,
                self._shutdown,
                shutdown_timeout_seconds=self._shutdown_timeout_seconds,
                cancellation=cancellation,
                terminal_output=terminal_output,
                on_complete=on_complete,
            )
            self._active[job_id] = worker
            worker.start()
        except BaseException as error:
            self._active.pop(job_id, None)
            try:
                remove_output(output_path)
            except BaseException as cleanup_error:
                error.add_note(
                    _error_message(
                        "background output cleanup failed", cleanup_error
                    )
                )
                log.exception("background output cleanup failed")
            raise
        return result

    def store_replacement(self, data):
        artifact = record_output(
            self._session_directory, data, kind=OUTPUT_KIND_TEXT
        )
        return Path(artifact["output_path"])

    def complete(
        self,
        job,
        status,
        elapsed_seconds,
        *,
        output_path=None,
        output_error=None,
        release_error=None,
    ):
        final_path = job["output_path"] if output_path is None else output_path
        if output_error is None:
            try:
                output_bytes = final_path.stat().st_size
            except OSError as error:
                output_error = _error_message(
                    "background result is unavailable", error
                )
                status = "error"
        with self._lock:
            held = self._active.pop(job["id"], None)
            if held is None:
                return
            completed = {
                "id": job["id"],
                "ai_name": job["ai_name"],
                "name": job["name"],
                "status": status,
                "elapsed_seconds": elapsed_seconds,
            }
            if output_error is None:
                completed["output_bytes"] = output_bytes
                completed["output_file"] = self._display_path(final_path)
            else:
                completed["output_error"] = output_error
            if release_error:
                completed["release_error"] = release_error
            if "cwd" in job:
                completed["cwd"] = job["cwd"]
            self._completed[job["id"]] = completed
            self._changed.notify_all()
        if self._notify is not None:
            try:
                self._notify(job["ai_name"])
            except Exception:
                log.exception(
                    "background completion notification failed id=%s", job["id"]
                )

    def processes(self, ai_name):
        observed = time.monotonic()
        with self._lock:
            jobs = [
                worker.job
                for worker in self._active.values()
                if worker.job["ai_name"] == ai_name
            ]
        rows = []
        for job in jobs:
            try:
                output_bytes = job["output_path"].stat().st_size
            except FileNotFoundError:
                output_bytes = 0
            rows.append({
                "id": job["id"],
                "name": job["name"],
                "status": "running",
                "elapsed_seconds": observed - job["started"],
                "output_bytes": output_bytes,
                "output_file": self._display_path(job["output_path"]),
                "command": self._display_command(job["command"]),
                **({"cwd": job["cwd"]} if "cwd" in job else {}),
            })
        return {"jobs": rows}

    def has_pending(self, ai_name=None):
        with self._lock:
            if ai_name is None:
                return bool(self._active)
            return any(
                worker.job["ai_name"] == ai_name
                for worker in self._active.values()
            )

    def completed_jobs(self):
        with self._lock:
            return [dict(job) for job in self._completed.values()]

    def wait_for_completion(self, timeout):
        with self._changed:
            if self._active:
                self._changed.wait(timeout)

    def close_jobs(self, ai_name, name):
        with self._lock:
            workers = self._matching_workers(ai_name, name)
        for worker in workers:
            worker.stop()
        for worker in workers:
            worker.close()

    def kill(self, ai_name, selector):
        with self._lock:
            selected = self._active.get(selector)
            if selected is not None and selected.job["ai_name"] == ai_name:
                workers = [selected]
            else:
                workers = self._matching_workers(ai_name, selector)
        for worker in workers:
            worker.stop()
        return {
            "killed": [worker.job["id"] for worker in workers],
            "unknown": [] if workers else [selector],
        }

    def _matching_workers(self, ai_name, name):
        return [
            worker
            for worker in self._active.values()
            if worker.job["ai_name"] == ai_name and worker.job["name"] == name
        ]

    def acknowledge(self, ai_name, ids):
        acknowledged = []
        unknown = []
        with self._lock:
            for job_id in dict.fromkeys(ids):
                job = self._completed.get(job_id)
                if job is not None and job["ai_name"] == ai_name:
                    acknowledged.append(job_id)
                else:
                    unknown.append(job_id)
            for job_id in acknowledged:
                del self._completed[job_id]
        return {"acknowledged": acknowledged, "unknown": unknown}

    def reminder(self, ai_name):
        with self._lock:
            jobs = [
                job
                for job in self._completed.values()
                if job["ai_name"] == ai_name
            ]
        if not jobs:
            return None
        lines = [
            "<clive>",
            (
                "Background work completed. Read an output file if its result "
                "matters, or call ack with its ID to stop this reminder."
            ),
        ]
        for job in jobs:
            directory = f"; cwd={escape(job['cwd'])}" if "cwd" in job else ""
            if "output_error" in job:
                detail = escape(safe_display_text(job["output_error"]))
                output = f"output unavailable: {detail}"
            else:
                output = (
                    f"{job['output_bytes']} bytes; {escape(job['output_file'])}"
                )
            if "release_error" in job:
                output += f"; {escape(safe_display_text(job['release_error']))}"
            lines.append(
                f"- {escape(job['id'])} {escape(job['name'])}: "
                f"{escape(job['status'])}; "
                f"{job['elapsed_seconds']:.3f}s; "
                f"{output}{directory}"
            )
        lines.append("</clive>")
        return "\n".join(lines)

    def _new_job_id(self):
        while True:
            job_id = random_id()
            if job_id not in self._active and job_id not in self._completed:
                return job_id

    def _display_path(self, path):
        return str(path.relative_to(self._session_directory))

    def _display_command(self, command):
        if len(command) <= PS_COMMAND_DISPLAY_LIMIT:
            return command
        kept = PS_COMMAND_DISPLAY_LIMIT - len("...")
        return f"{command[:kept]}..."


def _error_message(action, error):
    return f"{action}: {type(error).__name__}: {error}"


def _release_after_failed_start(callback, error):
    if callback is None:
        return
    try:
        callback()
    except BaseException as cleanup_error:
        error.add_note(
            _error_message("background resource release failed", cleanup_error)
        )
        log.exception("background resource release failed after start failure")


class JobControlTool(SessionControlTool):
    def __init__(self, name, description, schema, background, ai_name):
        super().__init__(name, description, schema)
        self._background = background
        self._ai_name = ai_name

    def _display_error(self, result):
        if result.failed:
            summary = result.failure_summary
            if summary is None and result.details is not None:
                summary = result.details.get("error")
            return ResultPresentation(
                "error",
                safe_display_text(summary, "Job control failed"),
                self.name,
            )
        if result.details is None:
            return ResultPresentation(
                "error", "Invalid job-control result", self.name
            )
        return None

    def _job_ids_for_display(self, values):
        return [
            safe_display_text(value, fallback="invalid ID") for value in values
        ]


class PsTool(JobControlTool):
    def __init__(self, background, ai_name):
        super().__init__(
            PS_TOOL_NAME,
            "Inspect running background tool calls for an explicit status "
            "request, troubleshooting, or cancellation. Do not poll for "
            "completion: Clive automatically notifies you, even while idle. "
            "End your turn if only waiting for background results.",
            {"type": "object", "properties": {}, "additionalProperties": False},
            background,
            ai_name,
        )

    def from_dict(self, fields, inputs):
        if fields:
            msg = "ps arguments must be an empty object"
            raise ValueError(msg)
        return PsTool(self._background, self._ai_name)

    def execute(self, cancel, output_path=None):
        return ToolResult.from_details(
            self._background.processes(self._ai_name)
        )

    def present(self, arguments, output):
        del arguments
        error = self._display_error(output)
        if error is not None:
            return error
        assert output.details is not None
        jobs = output.details["jobs"]
        if not jobs:
            return ResultPresentation("text", "No background jobs.")
        rows = []
        for job in jobs:
            elapsed = job["elapsed_seconds"]
            rows.append((
                safe_display_text(job.get("id")),
                safe_display_text(job.get("name")),
                safe_display_text(job.get("status")),
                f"{elapsed:.1f}s",
                safe_display_text(str(job.get("output_bytes", 0))),
                safe_display_text(job.get("output_file")),
                safe_display_text(job.get("command", ""), fallback=""),
            ))
        return ResultPresentation(
            "text", "\n".join(line.rstrip() for line in job_table_lines(rows))
        )


class KillTool(JobControlTool):
    def __init__(self, background, ai_name, *, job=None):
        super().__init__(
            KILL_TOOL_NAME,
            "Stop active background jobs by exact job ID or tool name.",
            {
                "type": "object",
                "properties": {
                    "job": {
                        "type": "string",
                        "minLength": 1,
                        "description": "Exact job ID or tool name to stop.",
                    }
                },
                "required": ["job"],
                "additionalProperties": False,
            },
            background,
            ai_name,
        )
        self._job = job

    def from_dict(self, fields, inputs):
        job = fields.get("job")
        if fields.keys() != {"job"} or not isinstance(job, str) or not job:
            msg = "kill requires one non-empty job string"
            raise ValueError(msg)
        return KillTool(self._background, self._ai_name, job=job)

    def execute(self, cancel, output_path=None):
        return ToolResult.from_details(
            self._background.kill(self._ai_name, self._job)
        )

    def present(self, arguments, output):
        del arguments
        error = self._display_error(output)
        if error is not None:
            return error
        assert output.details is not None
        killed = self._job_ids_for_display(output.details["killed"])
        unknown = self._job_ids_for_display(output.details["unknown"])
        lines = []
        if killed:
            lines.append(f"Stop requested: {', '.join(killed)}")
        if unknown:
            lines.append(f"No active job matched: {', '.join(unknown)}")
        if not lines:
            return ResultPresentation("error", "No job was selected", self.name)
        return ResultPresentation("text", "\n".join(lines))


class AckTool(JobControlTool):
    def __init__(self, background, ai_name, *, ids=()):
        super().__init__(
            ACK_TOOL_NAME,
            "Acknowledge completed background jobs and stop their reminders.",
            {
                "type": "object",
                "properties": {
                    "ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                    }
                },
                "required": ["ids"],
                "additionalProperties": False,
            },
            background,
            ai_name,
        )
        self._ids = ids

    def render_invocation(self, arguments):
        del arguments
        return ""

    def present(self, arguments, output):
        del arguments
        error = self._display_error(output)
        if error is not None:
            return error
        assert output.details is not None
        acknowledged = self._job_ids_for_display(output.details["acknowledged"])
        unknown = self._job_ids_for_display(output.details["unknown"])
        if not unknown:
            return ResultPresentation("empty")
        lines = []
        if acknowledged:
            lines.append(f"Acknowledged: {', '.join(acknowledged)}")
        lines.append(f"Unknown completed job IDs: {', '.join(unknown)}")
        return ResultPresentation("text", "\n".join(lines))

    def from_dict(self, fields, inputs):
        ids = fields.get("ids")
        if (
            fields.keys() != {"ids"}
            or not isinstance(ids, list)
            or not ids
            or not all(isinstance(item, str) for item in ids)
        ):
            msg = "ack requires a non-empty string ID list"
            raise ValueError(msg)
        return AckTool(self._background, self._ai_name, ids=tuple(ids))

    def execute(self, cancel, output_path=None):
        result = self._background.acknowledge(self._ai_name, self._ids)
        return ToolResult.from_details(result)

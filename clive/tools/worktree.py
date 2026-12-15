import json
import math
import os
import signal
import subprocess
import tempfile
import threading
import time
from datetime import datetime
from datetime import UTC
from pathlib import Path
from urllib.parse import quote

from clive.constants import WORKTREE_STATE_FILENAME
from clive.constants import WORKTREE_TOOL_NAME
from clive.directory_leases import DirectoryRemoval
from clive.output_artifacts import claim_output_writes
from clive.output_artifacts import new_output_path
from clive.providers.http import RequestCancelled
from clive.tools.arguments import ToolInputError
from clive.tools.process import run_process
from clive.tools.result import ToolResult
from clive.tools.tool import AICallableTool
from clive.tools.tool import output_artifact_result
from clive.tools.tool import resolve_cwd
from clive.tools.tool import ResultPresentation


class WorktreeCommandError(RuntimeError):
    def __init__(self, command, returncode):
        super().__init__(f"{command[0]} failed with exit status {returncode}")
        self.returncode = returncode


_UNBOUND = object()


class WorktreeTool(AICallableTool):
    def __init__(
        self,
        root,
        session_directory,
        *,
        ws_command,
        timeout_seconds,
        clock=time.monotonic,
        directory_in_use=None,
        workflow=None,
        action=_UNBOUND,
        branch=None,
        authorization=None,
        base=None,
        target=None,
        message=None,
        paths=None,
        expected_commit=None,
        cwd=None,
    ):
        if action is not _UNBOUND:
            self._validate_request(
                action,
                branch,
                authorization,
                base,
                target,
                message,
                paths,
                expected_commit,
            )
        super().__init__(
            WORKTREE_TOOL_NAME,
            "Manage a repository worktree without changing checkout branches. "
            "Actions: prepare, status, commit, integrate, remove. prepare uses "
            "ws with an explicit branch and base. commit requires paths and "
            "message; integrate requires the main checkout's target branch. "
            "Prepare and inspect worktrees without separate approval. "
            "For commit, integrate, and remove, set authorization to the "
            "action only when the user authorized it directly or through "
            "the requested outcome. No amend, push, "
            "forced removal, or conflict resolution. Integration is "
            "fast-forward only. Resolve divergent work in its worktree. "
            'Example: {"action":"prepare","branch":"small-fix",'
            '"base":"main"}.',
            {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "prepare",
                            "status",
                            "commit",
                            "integrate",
                            "remove",
                        ],
                    },
                    "branch": {"type": "string", "minLength": 1},
                    "base": {"type": "string", "minLength": 1},
                    "target": {"type": "string", "minLength": 1},
                    "message": {"type": "string", "minLength": 1},
                    "paths": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                    },
                    "expected_commit": {"type": "string", "minLength": 1},
                    "authorization": {
                        "type": "string",
                        "enum": ["commit", "integrate", "remove"],
                    },
                },
                "required": ["action", "branch"],
                "additionalProperties": False,
            },
        )
        if (
            not isinstance(ws_command, list | tuple)
            or not ws_command
            or not all(isinstance(part, str) and part for part in ws_command)
        ):
            message = "ws_command must be a nonempty argument sequence"
            raise ValueError(message)
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, int | float)
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            message = "worktree timeout must be finite and positive"
            raise ValueError(message)
        self._root = Path(root).resolve()
        self._directory = Path(session_directory)
        self._ws = (str(Path(ws_command[0]).expanduser()), *ws_command[1:])
        self._timeout = timeout_seconds
        self._clock = clock
        self._state_path = self._directory / WORKTREE_STATE_FILENAME
        if workflow is None:
            workflow = (threading.Lock(), {}, self._load())
        self._lock, self._started, self._records = workflow
        self._directory_in_use = directory_in_use
        self._action = action
        self._branch = branch
        self._base = base
        self._target = target
        self._message = message
        self._paths = ()
        if action == "commit":
            assert paths is not None
            self._paths = tuple(paths)
        self._expected_commit = expected_commit
        self._cwd = cwd

    def _load(self):
        try:
            records = json.loads(self._state_path.read_text())
        except FileNotFoundError:
            return {}
        if not isinstance(records, dict) or not all(
            isinstance(key, str) and isinstance(value, str)
            for key, value in records.items()
        ):
            message = "Invalid worktree workflow state"
            raise ValueError(message)
        return records

    def from_dict(self, fields, inputs):
        action = fields.get("action")
        try:
            return WorktreeTool(
                self._root,
                self._directory,
                ws_command=self._ws,
                timeout_seconds=self._timeout,
                clock=self._clock,
                directory_in_use=self._directory_in_use,
                workflow=(self._lock, self._started, self._records),
                action=action,
                branch=fields.get("branch"),
                authorization=fields.get("authorization"),
                base=fields.get("base") if action == "prepare" else None,
                target=fields.get("target") if action == "integrate" else None,
                message=fields.get("message") if action == "commit" else None,
                paths=fields.get("paths") if action == "commit" else None,
                expected_commit=fields.get("expected_commit")
                if action == "integrate"
                else None,
                cwd=inputs.cwd,
            )
        except ValueError as error:
            result = ToolResult.from_details(
                {
                    "status": "error",
                    "action": action,
                    "reason": str(error),
                    "elapsed_ms": 0,
                },
                failed=True,
            )
            raise ToolInputError(result) from error

    @staticmethod
    def _validate_request(
        action,
        branch,
        authorization,
        base,
        target,
        message,
        paths,
        expected_commit,
    ):
        if action not in ("prepare", "status", "commit", "integrate", "remove"):
            reason = "Unknown worktree action"
            raise ValueError(reason)
        if action not in ("status", "prepare") and authorization != action:
            reason = f"authorization must be {action!r} for this action"
            raise ValueError(reason)
        if not isinstance(branch, str) or not branch or "/" in branch:
            reason = "branch must be nonempty and must not contain /"
            raise ValueError(reason)
        if action == "prepare" and (
            not isinstance(base, str) or not base or base.startswith("-")
        ):
            reason = "prepare requires an explicit base revision"
            raise ValueError(reason)
        if action == "commit":
            if not isinstance(message, str) or not message.strip():
                reason = "commit requires a nonempty message"
                raise ValueError(reason)
            if not isinstance(paths, list | tuple) or not paths:
                reason = "commit requires explicit paths"
                raise ValueError(reason)
            if any(
                not isinstance(path, str)
                or not path
                or path.startswith(":")
                or Path(path).is_absolute()
                for path in paths
            ):
                reason = (
                    "commit paths must be literal paths inside its worktree"
                )
                raise ValueError(reason)
        if action == "integrate":
            if target not in ("main", "master"):
                reason = "integrate requires target main or master"
                raise ValueError(reason)
            if expected_commit is not None and (
                not isinstance(expected_commit, str) or not expected_commit
            ):
                reason = "expected_commit must be a nonempty string"
                raise ValueError(reason)

    def execute(self, cancel, output_path=None):
        if self._action is _UNBOUND:
            return ToolResult.error("worktree operation was not bound")
        started = self._clock()
        started_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        output = new_output_path(self._directory)
        if not self._lock.acquire(blocking=False):
            result = {
                "status": "error",
                "reason": "worktree lifecycle is busy; retry after it ends",
            }
            return ToolResult.from_details(result, failed=True)
        try:
            result = {"status": "ok", "action": self._action}
            try:
                with claim_output_writes((output,)) as claim:
                    claim.declare_terminal(output)
                    directory = resolve_cwd(self._root, self._cwd)
                    root, branch, worktree = self._locate_worktree(
                        directory, output, cancel
                    )
                    identity = f"{root}:{branch}"
                    result.update(
                        branch=branch,
                        main_checkout=str(root),
                        worktree=str(worktree),
                        cwd=str(directory),
                    )
                    self._perform(
                        root,
                        branch,
                        worktree,
                        output,
                        cancel,
                        started,
                        started_at,
                        directory,
                    )
                    commit = self._text(
                        root,
                        ["rev-parse", "--verify", f"refs/heads/{branch}"],
                        output,
                        cancel,
                    )
                    if identity in self._started:
                        workflow_elapsed = (
                            self._clock() - self._started[identity]
                        )
                    else:
                        workflow_elapsed = None
                    result.update(
                        branch=branch,
                        main_checkout=str(root),
                        worktree=str(worktree),
                        commit=commit,
                        worktree_exists=worktree.is_dir(),
                        workflow_started_at=self._records.get(identity),
                        workflow_elapsed_seconds=workflow_elapsed,
                    )
            except (OSError, ValueError, WorktreeCommandError) as error:
                result.update(status="error", reason=str(error))
            result["elapsed_ms"] = int((self._clock() - started) * 1000)
            if (
                result["status"] != "ok"
                and output.exists()
                and output.stat().st_size
            ):
                result["output_path"] = str(output)
            return output_artifact_result(
                ToolResult.from_details(
                    result, failed=result["status"] != "ok"
                ),
                native=True,
            )
        finally:
            self._lock.release()

    def _locate_worktree(self, directory, output, cancel):
        action = self._action
        branch = self._branch
        assert branch is not None
        common = self._text(
            directory,
            ["rev-parse", "--path-format=absolute", "--git-common-dir"],
            output,
            cancel,
        )
        root = Path(common).parent.resolve()
        literal = self._text(
            root, ["check-ref-format", "--branch", branch], output, cancel
        )
        if literal != branch:
            message = "branch must be a literal branch, not a revision alias"
            raise ValueError(message)
        worktree = root.parent / f"{root.name}-worktrees" / branch
        listing = self._text(
            root, ["worktree", "list", "--porcelain"], output, cancel
        )
        expected = None
        for block in listing.split("\n\n"):
            fields = dict(
                line.split(" ", 1) for line in block.splitlines() if " " in line
            )
            checkout = fields.get("worktree")
            current = fields.get("branch")
            if current == f"refs/heads/{branch}" and checkout != str(worktree):
                message = f"Branch {branch!r} is checked out at {checkout}"
                raise ValueError(message)
            if checkout == str(worktree):
                expected = current
        removed_status = (
            action == "status" and expected is None and not worktree.exists()
        )
        if (
            action != "prepare"
            and not removed_status
            and expected != f"refs/heads/{branch}"
        ):
            message = f"Expected worktree {worktree} on branch {branch!r}"
            raise ValueError(message)
        return root, branch, worktree

    def _perform(
        self,
        root,
        branch,
        worktree,
        output,
        cancel,
        started,
        started_at,
        directory,
    ):
        action = self._action
        if action == "prepare":
            identity = f"{root}:{branch}"
            if identity not in self._records:
                records = {**self._records, identity: started_at}
                self._save(records)
                self._records[identity] = started_at
                self._started[identity] = started
            self._command(
                root,
                [
                    *self._ws,
                    branch,
                    "--no-shell",
                    "--no-install",
                    "--base",
                    self._base,
                ],
                output,
                cancel,
            )
            return
        if action == "status":
            return
        if action == "commit":
            self._commit(worktree, output, cancel)
            return
        if action == "integrate":
            self._require_clean(worktree, output, cancel)
            self._integrate(root, branch, output, cancel)
            return
        if action == "remove":
            with DirectoryRemoval(self._directory, worktree):
                self._remove(directory, root, worktree, output, cancel)
            return
        message = "worktree operation was not bound"
        raise ValueError(message)

    def _remove(self, directory, root, worktree, output, cancel):
        self._require_clean(worktree, output, cancel)
        if self._live_shell(worktree):
            message = "Worktree has a live ws shell; exit that shell first"
            raise ValueError(message)
        if Path.cwd().is_relative_to(worktree):
            message = "Cannot remove the process working directory"
            raise ValueError(message)
        if directory.is_relative_to(worktree):
            message = "Cannot remove the call working directory"
            raise ValueError(message)
        if self._directory_in_use is not None and self._directory_in_use(
            worktree
        ):
            message = "Worktree is in use by an active operation"
            raise ValueError(message)
        self._text(root, ["worktree", "remove", str(worktree)], output, cancel)

    def _commit(self, worktree, output, cancel):
        paths = self._paths
        message = self._message
        for path in paths:
            if not (worktree / path).resolve().is_relative_to(worktree):
                problem = (
                    "commit paths must be literal paths inside its worktree"
                )
                raise ValueError(problem)
        staged = self._command(
            worktree,
            ["git", "diff", "--cached", "--name-only", "-z"],
            output,
            cancel,
        ).split(b"\0")
        selected = [Path(path) for path in paths]
        for name in staged:
            if not name:
                continue
            staged_path = Path(os.fsdecode(name))
            if not any(staged_path.is_relative_to(path) for path in selected):
                problem = (
                    "Unrelated staged paths exist; "
                    "preserve or commit them first"
                )
                raise ValueError(problem)
        self._text(
            worktree,
            ["--literal-pathspecs", "add", "--", *paths],
            output,
            cancel,
        )
        self._text(
            worktree,
            [
                "--literal-pathspecs",
                "commit",
                "--only",
                "-m",
                message,
                "--",
                *paths,
            ],
            output,
            cancel,
        )

    def _integrate(self, root, branch, output, cancel):
        target = self._target
        current = self._text(root, ["branch", "--show-current"], output, cancel)
        if current != target:
            problem = (
                f"Main checkout is on {current!r}, not {target!r}; "
                "no branch switched"
            )
            raise ValueError(problem)
        self._require_clean(root, output, cancel)
        source = self._text(
            root,
            ["rev-parse", "--verify", f"refs/heads/{branch}"],
            output,
            cancel,
        )
        expected = self._expected_commit
        if expected is not None and expected != source:
            problem = (
                "Source HEAD changed from expected_commit; "
                "inspect it before integration"
            )
            raise ValueError(problem)
        # --ff-only is authoritative even if another process changes a ref
        # after validation. It never creates merge conflicts on the target.
        try:
            self._text(root, ["merge", "--ff-only", source], output, cancel)
        except WorktreeCommandError as error:
            problem = (
                "Integration refused. Resolve divergence in the source "
                "worktree, then retry fast-forward integration"
            )
            raise ValueError(problem) from error

    def _require_clean(self, path, output, cancel):
        if self._text(path, ["status", "--porcelain"], output, cancel):
            message = f"Checkout is dirty: {path}; no changes discarded"
            raise ValueError(message)

    def _live_shell(self, worktree):
        runtime = os.environ.get("XDG_RUNTIME_DIR")
        if runtime:
            directory = Path(runtime) / "ws"
        else:
            directory = Path(tempfile.gettempdir()) / f"ws-{os.getuid()}"
        prefix = quote(str(worktree), safe="")
        for lock in directory.glob(f"{prefix}.*.lock"):
            try:
                pid = int(lock.name.rsplit(".", 2)[1])
            except ValueError:
                continue
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                continue
            except PermissionError:
                return True
            return True
        return False

    def _save(self, records):
        self._directory.mkdir(parents=True, exist_ok=True)
        temporary = self._state_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(records))
        temporary.replace(self._state_path)

    def _text(self, root, arguments, output, cancel):
        return (
            self
            ._command(root, ["git", *arguments], output, cancel)
            .decode("utf-8")
            .strip()
        )

    def _command(self, root, command, output, cancel, *, accepted=(0,)):
        if cancel.is_cancelled:
            raise RequestCancelled
        with output.open("a+b") as stream:
            start = stream.tell()
            outcome = run_process(
                command,
                root,
                stream,
                subprocess.STDOUT,
                timeout_seconds=self._timeout,
                cancel=cancel,
                interrupt_signal=signal.SIGKILL,
                stdin=None,
            )
            if (
                not outcome.timed_out
                and not cancel.is_cancelled
                and outcome.exit_code in accepted
            ):
                stream.seek(start)
                return stream.read()
        if outcome.timed_out:
            message = f"Worktree command timed out: {command[0]}"
            raise TimeoutError(message)
        if cancel.is_cancelled:
            raise RequestCancelled
        raise WorktreeCommandError(command, outcome.exit_code)

    def present(self, arguments, output):
        details = output.details
        if details is None or "status" not in details:
            return super().present(arguments, output)
        if output.failed:
            raw = output.artifact_path
            return ResultPresentation(
                "error",
                details["reason"],
                arguments.get("key", self.name),
                raw_paths=() if raw is None else (raw,),
            )
        rows = [
            f"{details['action']}: {details['worktree']}",
            f"Commit: {details['commit']}",
            f"Action elapsed: {details['elapsed_ms']}ms",
        ]
        elapsed = details.get("workflow_elapsed_seconds")
        if elapsed is not None:
            rows.append(f"Workflow elapsed: {elapsed:.3f}s")
        elif details.get("workflow_started_at") is not None:
            rows.append("Workflow elapsed: unknown after restart")
        return ResultPresentation("text", "\n".join(rows))

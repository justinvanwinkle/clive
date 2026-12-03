import json
import threading
from contextlib import nullcontext
from pathlib import Path

from clive.constants import DIRECTORY_STATE_DIRECTORY
from clive.constants import POPD_TOOL_NAME
from clive.constants import PUSHD_TOOL_NAME
from clive.constants import PWD_TOOL_NAME
from clive.directory_leases import DirectoryAdmission
from clive.directory_leases import DirectoryLease
from clive.directory_leases import read_directory_state
from clive.tools.result import ToolResult
from clive.tools.tool import SessionControlTool


class DirectoryState:
    """Own one agent's directory stack without changing process state."""

    def __init__(self, base, *, path=None, stack=()):
        self._lock = threading.Lock()
        self._path = None if path is None else Path(path)
        self._base = Path(base).expanduser().resolve()
        self._stack = tuple(
            Path(value).expanduser().resolve() for value in stack
        )
        if self._path is not None and self._path.exists():
            state = read_directory_state(self._path)
            self._base = Path(state["base"])
            self._stack = tuple(Path(value) for value in state["stack"])
        elif self._path is not None:
            with self._admission():
                self._replace(self._stack)

    def _admission(self):
        if self._path is None:
            return nullcontext()
        directory = self._path.parent
        if directory.parent.name == DIRECTORY_STATE_DIRECTORY:
            directory = directory.parent.parent
        return DirectoryAdmission(directory)

    def lease(self, directory):
        with self._lock:
            selected = self._effective()
            lease = DirectoryLease(directory, selected, state_path=self._path)
            try:
                self._check_stack_entry(selected)
            except BaseException:
                lease.close()
                raise
            return lease

    def _effective(self):
        return self._stack[-1] if self._stack else self._base

    @property
    def current(self):
        with self._lock:
            return str(self._effective())

    def _resolve(self, value, base):
        if value is None:
            return base
        return (base / Path(value).expanduser()).resolve()

    def _check_stack_entry(self, path):
        if not path.is_dir():
            message = f"working directory does not exist: {path}"
            raise ValueError(message)

    def resolve(self, cwd=None):
        with self._lock:
            return self._resolve(cwd, self._effective())

    def push(self, path, cwd=None):
        if not isinstance(path, str) or not path.strip():
            message = "pushd requires a non-empty directory path"
            raise ValueError(message)
        with self._lock:
            with self._admission():
                base = self._resolve(cwd, self._effective())
                selected = self._resolve(path, base)
                self._check_stack_entry(selected)
                self._replace((*self._stack, selected))
            return self._snapshot()

    def pop(self):
        with self._lock:
            if not self._stack:
                message = "directory stack is empty; no directory was popped"
                raise ValueError(message)
            with self._admission():
                stack = self._stack[:-1]
                self._check_stack_entry(stack[-1] if stack else self._base)
                self._replace(stack)
            return self._snapshot()

    def _replace(self, stack):
        if self._path is not None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self._path.with_suffix(".tmp")
            value = {"base": str(self._base), "stack": list(map(str, stack))}
            temporary.write_text(json.dumps(value), encoding="utf-8")
            temporary.replace(self._path)
        self._stack = tuple(stack)

    def _snapshot(self):
        return {
            "base": str(self._base),
            "stack": list(map(str, self._stack)),
            "cwd": str(self._effective()),
        }

    def snapshot(self):
        with self._lock:
            return self._snapshot()

    def report(self):
        state = self.snapshot()
        return (
            "Current agent directory context (application state):\n"
            + json.dumps(state, ensure_ascii=False)
            + "\nExplicit cwd overrides apply only to that tool call."
        )

    def fork(self, shared_history, *, path=None):
        with self._lock:
            return DirectoryState(
                self._base if shared_history else self._effective(),
                path=path,
                stack=self._stack if shared_history else (),
            )


class DirectoryTool(SessionControlTool):
    def __init__(self, state, name, *, path=None, directory=None):
        descriptions = {
            PUSHD_TOOL_NAME: (
                "Push a directory onto this agent's directory stack. Relative "
                "paths use the call cwd. Other agents are unchanged."
            ),
            POPD_TOOL_NAME: (
                "Pop this agent's directory stack. Fail if it is empty."
            ),
            PWD_TOOL_NAME: (
                "Report this agent's base, directory stack and effective cwd."
            ),
        }
        properties = {}
        required = []
        if name == PUSHD_TOOL_NAME:
            properties["path"] = {"type": "string", "minLength": 1}
            required.append("path")
        super().__init__(
            name,
            descriptions[name],
            {
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
        )
        self._state = state
        self._path = path
        self._directory = directory

    def from_dict(self, fields, inputs):
        allowed = {"path"} if self.name == PUSHD_TOOL_NAME else set()
        if fields.keys() - allowed:
            msg = "unknown directory operation argument"
            raise ValueError(msg)
        return DirectoryTool(
            self._state,
            self.name,
            path=fields.get("path"),
            directory=inputs.cwd,
        )

    def execute(self, cancel, output_path=None):
        if cancel.is_cancelled:
            return ToolResult.error("directory operation cancelled")
        try:
            if self.name == PUSHD_TOOL_NAME:
                result = self._state.push(self._path, self._directory)
            elif self.name == POPD_TOOL_NAME:
                result = self._state.pop()
            else:
                result = self._state.snapshot()
        except (OSError, ValueError) as error:
            return ToolResult.error(str(error))
        return ToolResult.from_details({"status": "ok", **result})


def directory_tools(state):
    return tuple(
        DirectoryTool(state, name)
        for name in (PUSHD_TOOL_NAME, POPD_TOOL_NAME, PWD_TOOL_NAME)
    )

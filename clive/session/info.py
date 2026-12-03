import json
import logging
import os
import re
import stat
import threading
from datetime import datetime
from datetime import UTC

from clive.constants import AI_REGISTRY_FILENAME
from clive.constants import COMPACTION_HISTORY_FILENAME
from clive.constants import SESSION_INFO_TOOL_NAME
from clive.constants import SESSION_TIMESTAMP_FORMAT
from clive.tools.result import ToolResult
from clive.tools.tool import ResultPresentation
from clive.tools.tool import safe_display_text
from clive.tools.tool import SessionControlTool
from clive.tools.tool import tool_failure_summary

log = logging.getLogger(__name__)

_LEGACY_CONVERSATION_PATTERN = re.compile(
    r"conversation(?:\.[^.]+)?\.\d+\.jsonl\Z"
)


class CompactionHistory:
    """Own the durable, cross-AI record of compaction outcomes."""

    def __init__(self, session_directory):
        self._path = session_directory / COMPACTION_HISTORY_FILENAME
        self._lock = threading.Lock()

    def record(self, ai_name, trigger, result):
        if result is None:
            return
        event = {
            "timestamp": _timestamp(datetime.now(UTC).timestamp()),
            "ai": ai_name,
            "trigger": trigger,
            **result,
        }
        line = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
        try:
            with self._lock:
                with self._path.open("a", encoding="utf-8") as stream:
                    stream.write(f"{line}\n")
        except OSError:
            log.exception("failed to record compaction history")


class SessionInfo:
    """Build consistent snapshots for the user command and AI tool."""

    def __init__(self, session_directory, ai_sessions, usage_ledger):
        self._session_directory = session_directory
        self._ai_sessions = tuple(ai_sessions)
        self._usage_ledger = usage_ledger

    def report(self):
        warnings = []
        snapshot = datetime.now(UTC)
        started = _session_started(self._session_directory.name)
        root, root_warnings = _directory_stats(self._session_directory)
        warnings.extend(root_warnings)
        files = []
        directories = []
        try:
            entries = sorted(
                self._session_directory.iterdir(), key=lambda path: path.name
            )
        except OSError as error:
            warnings.append(f"cannot list session directory: {error}")
            entries = []
        for path in entries:
            info, entry_warnings = _entry_stats(path)
            warnings.extend(entry_warnings)
            if info is None:
                continue
            if info["kind"] == "directory":
                stats, dir_warnings = _directory_stats(path)
                warnings.extend(dir_warnings)
                directories.append({"name": path.name, **stats})
            elif info["kind"] == "file":
                files.append({"name": path.name, **info})
        registry, registry_warnings = _read_registry(
            self._session_directory / AI_REGISTRY_FILENAME
        )
        warnings.extend(registry_warnings)
        compactions, compaction_warnings = _read_jsonl(
            self._session_directory / COMPACTION_HISTORY_FILENAME
        )
        warnings.extend(compaction_warnings)
        names = sorted(
            {ai.name for ai in self._ai_sessions}
            | set(self._usage_ledger.ai_names())
        )
        usage_by_ai = {name: self._usage_ledger.totals(name) for name in names}
        usage_total = {
            key: sum(totals[key] for totals in usage_by_ai.values())
            for key in (
                "input_tokens",
                "cached_tokens",
                "cache_write_tokens",
                "output_tokens",
            )
        }
        legacy = [
            file
            for file in files
            if _LEGACY_CONVERSATION_PATTERN.fullmatch(file["name"])
        ]
        logs = []
        for file in files:
            name = file["name"]
            if name in {
                "prefix.log",
                "shell.log",
                "clive.log",
            } or name.startswith("clive.log."):
                logs.append(file)
        active_ais = []
        for ai in self._ai_sessions:
            client = ai.model_client
            active_ais.append({
                "name": ai.name,
                "primary": ai.primary,
                "provider": client.provider,
                "model": client.model,
                "conversation_items": len(ai.history),
            })
        if started is None:
            started_at = None
            elapsed_seconds = None
        else:
            started_at = started.isoformat()
            elapsed_seconds = max(0, int((snapshot - started).total_seconds()))
        return {
            "session": {
                "id": self._session_directory.name,
                "directory": str(self._session_directory),
                "snapshot_at": snapshot.isoformat(),
                "started_at": started_at,
                "elapsed_seconds": elapsed_seconds,
                **root,
            },
            "ais": registry,
            "active_ais": active_ais,
            "usage": {"total": usage_total, "by_ai": usage_by_ai},
            "logs": logs,
            "files": files,
            "directories": directories,
            "compactions": {
                "file": COMPACTION_HISTORY_FILENAME,
                "count": len(compactions),
                "history": compactions,
            },
            "legacy_conversation_archives": {
                "count": len(legacy),
                "bytes": sum(item["bytes"] for item in legacy),
                "files": [item["name"] for item in legacy],
            },
            "warnings": warnings,
        }


class SessionInfoTool(SessionControlTool):
    def __init__(self, session_info):
        super().__init__(
            SESSION_INFO_TOOL_NAME,
            "Report session files, aggregate sizes, usage, and compactions.",
            {"type": "object", "properties": {}, "additionalProperties": False},
        )
        self._session_info = session_info

    def report(self):
        return self._session_info.report()

    def from_dict(self, fields, inputs):
        if fields:
            message = "session_info takes no operation arguments"
            raise ValueError(message)
        return SessionInfoTool(self._session_info)

    def execute(self, cancel, output_path=None):
        report = self.report()
        text = json.dumps(report, ensure_ascii=False)
        return ToolResult(text, details=report)

    def present(self, arguments, output):
        key = arguments.get("key", SESSION_INFO_TOOL_NAME)
        if not isinstance(key, str) or key.lstrip().startswith(("{", "[")):
            key = SESSION_INFO_TOOL_NAME
        else:
            key = safe_display_text(key, SESSION_INFO_TOOL_NAME)
        if output.failed:
            return ResultPresentation(
                "error", tool_failure_summary(output), key
            )
        try:
            text = _format_session_info(output.details)
        except AttributeError, KeyError, TypeError, ValueError, RecursionError:
            return ResultPresentation(
                "error", "invalid session information", key
            )
        return ResultPresentation("text", text)


def _format_session_info(report):
    session = report["session"]
    lines = [
        f"Session: {_text(session['id'])}",
        f"Directory: {_text(session['directory'])}",
        f"Snapshot: {_text(session['snapshot_at'])}",
        (
            f"Storage: {_number(session['files'])} files, "
            f"{_number(session['directories'])} directories, "
            f"{_number(session['bytes'])} bytes"
        ),
    ]
    if session["started_at"] is not None:
        lines.append(f"Started: {_text(session['started_at'])}")
    if session["elapsed_seconds"] is not None:
        lines.append(f"Elapsed: {_number(session['elapsed_seconds'])} seconds")

    lines.append("Token usage:")
    usage = report["usage"]
    lines.append(f"  Total: {_format_usage(usage['total'])}")
    for name, totals in usage["by_ai"].items():
        lines.append(f"  {_text(name)}: {_format_usage(totals)}")

    if report["active_ais"]:
        lines.append("Active agents:")
        for agent in report["active_ais"]:
            primary = " (primary)" if agent["primary"] else ""
            lines.append(
                f"  {_text(agent['name'])}{primary}: "
                f"{_text(agent['provider'])} / {_text(agent['model'])}, "
                f"{_number(agent['conversation_items'])} conversation items"
            )
    registered = []
    for agent in report["ais"]:
        if isinstance(agent, dict) and isinstance(agent.get("name"), str):
            registered.append(agent)
    if registered:
        lines.append("Registered agents:")
        for agent in registered:
            details = [
                _text(agent[field])
                for field in ("provider", "model", "file")
                if isinstance(agent.get(field), str)
            ]
            suffix = f": {', '.join(details)}" if details else ""
            lines.append(f"  {_text(agent['name'])}{suffix}")

    if report["files"]:
        lines.append("Files:")
        for item in report["files"]:
            lines.append(
                f"  {_text(item['name'])}: {_number(item['bytes'])} bytes, "
                f"modified {_text(item['modified'])}"
            )
    if report["directories"]:
        lines.append("Directories:")
        for item in report["directories"]:
            lines.append(
                f"  {_text(item['name'])}: {_number(item['files'])} files, "
                f"{_number(item['directories'])} directories, "
                f"{_number(item['bytes'])} bytes"
            )

    compactions = report["compactions"]
    lines.append(f"Compactions: {_number(compactions['count'])}")
    for event in compactions["history"]:
        lines.append(f"  {_format_compaction(event)}")
    archives = report["legacy_conversation_archives"]
    lines.append(
        f"Legacy conversation archives: {_number(archives['count'])}, "
        f"{_number(archives['bytes'])} bytes"
    )
    for name in archives["files"]:
        lines.append(f"  {_text(name)}")
    if report["warnings"]:
        lines.append("Warnings:")
        for warning in report["warnings"]:
            lines.append(
                f"  {safe_display_text(warning, 'warning unavailable')}"
            )
    return "\n".join(lines)


def _format_usage(usage):
    return (
        f"input {_number(usage['input_tokens'])}, "
        f"cached {_number(usage['cached_tokens'])}, "
        f"cache write {_number(usage['cache_write_tokens'])}, "
        f"output {_number(usage['output_tokens'])}"
    )


def _format_compaction(event):
    details = [
        _text(event[field])
        for field in ("timestamp", "ai", "trigger")
        if isinstance(event.get(field), str)
    ]
    if all(
        type(event.get(field)) is int
        for field in (
            "before_items",
            "after_items",
            "before_tokens",
            "after_tokens",
        )
    ):
        details.append(
            f"{event['before_items']} -> {event['after_items']} items, "
            f"{event['before_tokens']} -> {event['after_tokens']} tokens"
        )
    if event.get("error") is not None:
        error = safe_display_text(event["error"], "failure details unavailable")
        details.append(f"error: {error}")
    return "; ".join(details) if details else "compaction event"


def _text(value):
    text = value.replace("\n", " ").replace("\r", " ")
    try:
        decoded = json.loads(text)
    except ValueError, RecursionError:
        decoded = None
    if isinstance(decoded, (dict, list)):
        return "details omitted"
    return safe_display_text(text)


def _number(value):
    if type(value) is not int or value < 0:
        raise ValueError
    return value


def _directory_stats(path):
    warnings = []
    file_count = 0
    directory_count = 0
    byte_count = 0
    modified = None
    stack = [path]
    while stack:
        directory = stack.pop()
        try:
            entries = list(os.scandir(directory))
        except OSError as error:
            warnings.append(f"cannot scan {directory}: {error}")
            continue
        for entry in entries:
            try:
                metadata = entry.stat(follow_symlinks=False)
            except OSError as error:
                warnings.append(f"cannot stat {entry.path}: {error}")
                continue
            if modified is None or metadata.st_mtime > modified:
                modified = metadata.st_mtime
            if stat.S_ISREG(metadata.st_mode):
                file_count += 1
                byte_count += metadata.st_size
            elif stat.S_ISDIR(metadata.st_mode):
                directory_count += 1
                stack.append(entry.path)
    stats = {
        "files": file_count,
        "directories": directory_count,
        "bytes": byte_count,
        "latest_modified": None if modified is None else _timestamp(modified),
    }
    return stats, warnings


def _entry_stats(path):
    warnings = []
    try:
        metadata = path.stat(follow_symlinks=False)
    except OSError as error:
        return None, [f"cannot stat {path}: {error}"]
    if stat.S_ISREG(metadata.st_mode):
        kind = "file"
    elif stat.S_ISDIR(metadata.st_mode):
        kind = "directory"
    elif stat.S_ISLNK(metadata.st_mode):
        kind = "symlink"
    else:
        kind = "other"
    result = {
        "kind": kind,
        "bytes": metadata.st_size,
        "modified": _timestamp(metadata.st_mtime),
    }
    if kind == "symlink":
        try:
            result["target"] = os.readlink(path)
        except OSError as error:
            warnings.append(f"cannot read link {path}: {error}")
    return result, warnings


def _read_registry(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [], []
    except (OSError, ValueError) as error:
        return [], [f"cannot read {path.name}: {error}"]
    if not isinstance(value, list):
        return [], [f"{path.name} does not contain a list"]
    return value, []


def _read_jsonl(path):
    records = []
    warnings = []
    try:
        with path.open(encoding="utf-8") as stream:
            for line_number, line in enumerate(stream, 1):
                try:
                    value = json.loads(line)
                except ValueError as error:
                    warnings.append(
                        f"cannot read {path.name}:{line_number}: {error}"
                    )
                    continue
                if isinstance(value, dict):
                    records.append(value)
                else:
                    warnings.append(
                        f"{path.name}:{line_number} is not an object"
                    )
    except FileNotFoundError:
        pass
    except OSError as error:
        warnings.append(f"cannot read {path.name}: {error}")
    return records, warnings


def _timestamp(value):
    return datetime.fromtimestamp(value, UTC).isoformat()


def _session_started(name):
    timestamp, separator, _identifier = name.partition("_")
    if not separator:
        return None
    try:
        return datetime.strptime(timestamp, SESSION_TIMESTAMP_FORMAT).replace(
            tzinfo=UTC
        )
    except ValueError:
        return None

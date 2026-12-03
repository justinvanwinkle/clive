import json
import logging
import re
import shlex
from abc import ABC
from abc import abstractmethod
from copy import deepcopy
from pathlib import Path
from xml.sax.saxutils import escape
from xml.sax.saxutils import quoteattr

from clive.constants import CALL_STYLE
from clive.constants import CODE_STYLE
from clive.constants import COMMAND_OUTPUT_DIRECTORY
from clive.constants import FILTER_RESULT_PRODUCER
from clive.constants import JSON_QUERY_FILTER_FIELD
from clive.constants import OUTPUT_DISPLAY_FIELD
from clive.constants import OUTPUT_DISPLAY_REFERENCE
from clive.constants import REASONING_STYLE
from clive.constants import REJECTED_TOOL_RESULT_KEY
from clive.constants import REJECTION_RESULT_PRODUCER
from clive.constants import RIPGREP_FILTER_FIELD
from clive.constants import STRIP_ANSI_COLORS_FIELD
from clive.constants import TOOL_EXPECT_REQUIRED_MESSAGE
from clive.constants import TOOL_KEY_FIELD
from clive.constants import TOOL_NAME_STYLE
from clive.terminal.plain import render_terminal_output
from clive.tools.arguments import add_invocation_fields

log = logging.getLogger(__name__)

_CSI_SEQUENCE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_STRUCTURED_FRAGMENT = re.compile(
    r'(?:\{\s*(?:"|[\{\[\}]|\d|true\b|false\b|null\b|$)'
    r"|(?<![\w.])\[\s*\]"
    r'|\[\s*(?:"|[\{\[]|true\b|false\b|null\b|-?\d(?!\d*\]\.)|$))'
)
_DATA_URI = re.compile(r"(?<!\w)data:[^\s,]*,", re.IGNORECASE)
_ENCODED_TOKEN = re.compile(
    r"(?:[A-Za-z0-9+/]{32,}|[A-Za-z0-9+/_-]{120,})={0,2}"
)
_PADDED_TOKEN = re.compile(r"(?<![\w-])[A-Za-z0-9+/_-]{16,}={1,2}(?![\w-])")
_ENCODED_JSON = re.compile(r"(?<![\w-])(?:eyJ|W3s)[A-Za-z0-9_-]{12,}={0,2}")


def _without_terminal_controls(value):
    if isinstance(value, str):
        controls = ("\x1b", "\x9b", "\r", "\b")
        if not any(control in value for control in controls):
            return value
        return render_terminal_output(value)
    if isinstance(value, list):
        return [_without_terminal_controls(item) for item in value]
    if isinstance(value, dict):
        return {
            key: _without_terminal_controls(item) for key, item in value.items()
        }
    return value


def _styled(text, style):
    return f"\x1b[0;{style}m{text}"


def _argument(value):
    if isinstance(value, str):
        if value.isprintable():
            return shlex.quote(value)
        return json.dumps(value, ensure_ascii=False)
    if value is None or isinstance(value, bool):
        return json.dumps(value)
    if isinstance(value, (dict, list)):
        return shlex.quote(
            json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        )
    return str(value)


def safe_display_text(value, fallback="details omitted"):
    """Keep useful text without displaying structured or encoded payloads."""
    if not isinstance(value, str) or not value.strip():
        return fallback
    text = value.strip()
    try:
        parsed = json.loads(text)
    except ValueError, RecursionError:
        parsed = None
    if isinstance(parsed, dict):
        for field in ("error", "reason", "message"):
            if isinstance(parsed.get(field), str):
                try:
                    return safe_display_text(parsed[field], fallback)
                except RecursionError:
                    return fallback
        return fallback
    if isinstance(parsed, list):
        return fallback
    if isinstance(parsed, str):
        if parsed != text:
            try:
                return safe_display_text(parsed, fallback)
            except RecursionError:
                return fallback
        return fallback
    lines = []
    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("{"):
            break
        matches = (_STRUCTURED_FRAGMENT.search(line), _encoded_fragment(line))
        offsets = [match.start() for match in matches if match is not None]
        if offsets:
            line = line[: min(offsets)].rstrip()
            if line:
                lines.append(line)
            break
        lines.append(line)
    visible = "\n".join(lines).strip()
    if not visible:
        return fallback
    return visible if len(visible) <= 240 else visible[:237] + "..."


def _safe_display_block(text):
    try:
        parsed = json.loads(text)
    except ValueError, RecursionError:
        parsed = None
    if isinstance(parsed, dict | list):
        return safe_display_text(text)
    lines = []
    for line in text.splitlines():
        if not line.strip():
            lines.append("")
            continue
        indent = line[: len(line) - len(line.lstrip())]
        lines.append(indent + safe_display_text(line))
        if (
            line.lstrip().startswith("{")
            or _STRUCTURED_FRAGMENT.search(line)
            or _encoded_fragment(line)
        ):
            break
    return "\n".join(lines)


def _encoded_fragment(text):
    matches = [
        match
        for match in (
            _DATA_URI.search(text),
            _PADDED_TOKEN.search(text),
            _ENCODED_JSON.search(text),
        )
        if match is not None
    ]
    matches.extend(
        match
        for match in _ENCODED_TOKEN.finditer(text)
        if len(set(match.group())) >= 12
    )
    return min(matches, key=lambda match: match.start()) if matches else None


def contains_encoded_payload(text):
    return isinstance(text, str) and _encoded_fragment(text) is not None


def display_tool_argument(value):
    if isinstance(value, dict):
        return f"<{len(value)} fields>"
    if isinstance(value, list):
        return f"<{len(value)} items>"
    if isinstance(value, str):
        return _argument(safe_display_text(value))
    return _argument(value)


def invocation_resources(arguments):
    expectation = arguments.get("expect", {})
    if isinstance(expectation, dict):
        return tuple(expectation.items())
    # Display rejected input faithfully; rendering neither validates a call
    # for execution nor repairs a malformed expectation into an empty one.
    return (("expect", expectation),)


def resolve_cwd(root, cwd=None):
    """Resolve a call-local directory without changing process state."""
    if cwd is not None and (not isinstance(cwd, str) or not cwd):
        message = "cwd must be a non-empty string"
        raise ValueError(message)
    root = Path(root).expanduser().resolve()
    directory = root if cwd is None else root / Path(cwd).expanduser()
    directory = directory.resolve()
    if not directory.is_dir():
        message = f"cwd is not a directory: {directory}"
        raise ValueError(message)
    return directory


def path_instruction_directories(cwd, path):
    if not isinstance(path, str) or not path:
        return ()
    return ((Path(cwd) / Path(path).expanduser()).parent,)


class PresentationValue:
    __match_args__: tuple[str, ...] = ()

    def __init__(self, values):
        for name, value in zip(self.__match_args__, values, strict=True):
            object.__setattr__(self, name, value)

    def __setattr__(self, name, value):
        message = f"cannot assign to field {name!r}"
        raise AttributeError(message)

    def __delattr__(self, name):
        message = f"cannot delete field {name!r}"
        raise AttributeError(message)

    def _field_values(self):
        return tuple(self.__dict__[name] for name in self.__match_args__)

    def __eq__(self, other):
        if type(self) is not type(other):
            return NotImplemented
        return self._field_values() == other._field_values()

    def __hash__(self):
        return hash(self._field_values())

    def __repr__(self):
        fields = ", ".join(
            f"{name}={self.__dict__[name]!r}" for name in self.__match_args__
        )
        return f"{type(self).__qualname__}({fields})"


class Invocation(PresentationValue):
    __match_args__ = ("key", "command", "arguments", "resources", "background")

    key: str
    command: tuple[str, ...]
    arguments: tuple[tuple[str, object], ...]
    resources: tuple[tuple[str, object], ...]
    background: bool

    def __init__(
        self,
        key,
        command,
        arguments=(),
        resources=(),
        # Retain the existing positional value-construction contract.
        background=False,  # noqa: FBT002
    ):
        super().__init__((key, command, arguments, resources, background))

    def render(self):
        command = " ".join(display_tool_argument(part) for part in self.command)
        return render_invocation_line(
            self.key, command, self.arguments, self.resources, self.background
        )


def render_invocation_line(key, command, arguments, resources, background):
    key = safe_display_text(key, "tool")
    line = _styled(f"{key}: ", CODE_STYLE)
    line += _styled(command, TOOL_NAME_STYLE)
    for name, value in arguments:
        shown = display_tool_argument(value)
        label = safe_display_text(name, "argument")
        line += _styled(f" {label}={shown}", CALL_STYLE)
    limits = []
    for name, value in resources:
        label = "timeout" if name == "expected_time" else name
        label = safe_display_text(label, "resource")
        limits.append(f"{label}={display_tool_argument(value)}")
    if limits:
        line += _styled(f" {' '.join(limits)}", REASONING_STYLE)
    if background:
        line += _styled(" background=true", REASONING_STYLE)
    return f"{line}\n"


class ResultPresentation(PresentationValue):
    __match_args__ = ("kind", "payload", "key", "raw_paths")

    kind: str
    payload: str
    key: str
    raw_paths: tuple[str, ...]

    def __init__(self, kind, payload="", key="", raw_paths=()):
        super().__init__((kind, payload, key, raw_paths))

    def render(self):
        if self.kind == "empty":
            return None
        if self.kind == "xml":
            return self.payload
        if self.kind == "raw":
            return _raw_result((*self.raw_paths, self.payload))
        markdown = f'<clive markdown="true">{escape(self.payload)}</clive>'
        if self.kind == "raw_markdown":
            raw = _raw_result(self.raw_paths) if self.raw_paths else ""
            return f"{raw}{markdown}"
        if self.kind == "markdown":
            return markdown
        if self.kind == "error":
            text = escape(f"{self.key}: error: {self.payload}".rstrip())
            raw = _raw_references(self.raw_paths)
            status = f'<span color="#E06C75">{text}</span>'
            return f"<clive>{raw}{status}</clive>"
        return f"<clive>{escape(self.payload)}</clive>"


def _raw_result(paths):
    return f"<clive>{_raw_references(paths)}</clive>"


def output_file_references(result):
    """Describe stored output without displaying or decoding its payload."""
    if "artifacts" in result:
        return "\n".join(
            output_file_references(item) for item in result["artifacts"]
        )
    references = []
    for field, label in (
        ("raw_output_path", "Original output"),
        ("output_path", "Command output"),
    ):
        path = result.get(field)
        if not isinstance(path, str):
            continue
        size = result.get("bytes") if field == "output_path" else None
        suffix = f" ({size} bytes)" if isinstance(size, int) else ""
        if "mime" in result:
            suffix += f" [{result['mime']}]"
        references.append(
            f'{label}{escape(suffix)}: <ref type="file" path={quoteattr(path)}>'
            f"{escape(path)}</ref>"
        )
    return "\n".join(references)


def _raw_references(paths):
    references = []
    for value in paths:
        path = Path(value)
        shown = path.name
        if path.parent.name == COMMAND_OUTPUT_DIRECTORY:
            shown = f"{COMMAND_OUTPUT_DIRECTORY}/{shown}"
        references.append(f"<command-output path={quoteattr(shown)}/>")
    return "".join(references)


def output_artifact_result(result, *, native=False):
    if result.details is None:
        return result
    path = result.details.get("output_path")
    if path is None:
        return result
    return result._replace(artifact_path=path, native=native)


class ToolOperation(ABC):
    workspace_access = True
    terminal_output = False
    read_only_safe = False

    def background_command(self):
        return ""

    def result_filter_directory(self, cwd):
        return cwd

    @property
    def discard_on_cancel(self):
        return False

    def instruction_directories(self):
        return ()

    @abstractmethod
    def execute(self, cancel, output_path=None):
        raise NotImplementedError


class ToolDefinition(ABC):
    background_allowed = True
    after_budget = False
    result_filter_allowed = True
    expectation_error = TOOL_EXPECT_REQUIRED_MESSAGE

    def __init__(
        self,
        name,
        description,
        input_schema,
        *,
        requires_key=True,
        supports_ansi_stripping=False,
    ):
        self._name = name
        self._description = description
        self._input_schema = deepcopy(input_schema)
        self._supports_ansi_stripping = supports_ansi_stripping
        properties = add_invocation_fields(
            self._input_schema, requires_key=requires_key
        )
        if supports_ansi_stripping:
            properties[STRIP_ANSI_COLORS_FIELD] = {
                "type": "boolean",
                "default": True,
                "description": (
                    "Render ANSI and TTY control sequences as final plain "
                    "text in the result sent to the AI. Terminal display "
                    "always preserves the original bytes. Leave enabled "
                    "unless the task needs to inspect terminal controls."
                ),
            }

    @property
    def name(self):
        return self._name

    @property
    def description(self):
        return self._description

    @property
    def input_schema(self):
        return self._input_schema

    def responses_definition(self):
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": self.input_schema,
            "strict": False,
        }

    def model_output(self, arguments, output):
        if output.model_content is not None:
            return output.model_content
        if not self._supports_ansi_stripping:
            return output.text
        return command_model_output(arguments, output)

    @abstractmethod
    def from_dict(self, fields, inputs):
        raise NotImplementedError

    def invocations(self, arguments):
        resources = invocation_resources(arguments)
        domain = []
        excluded = {
            TOOL_KEY_FIELD,
            "expect",
            "background",
            STRIP_ANSI_COLORS_FIELD,
        }
        for key, value in arguments.items():
            if key in excluded:
                continue
            domain.append((key, value))
        return (
            Invocation(
                key=arguments.get(TOOL_KEY_FIELD, self.name),
                command=(self.name,),
                arguments=tuple(domain),
                resources=resources,
                background=arguments.get("background") is True,
            ),
        )

    def render_invocation(self, arguments):
        if not isinstance(arguments, dict):
            return Invocation(
                self.name, (self.name,), (("arguments", arguments),)
            ).render()
        invocations = [*self.invocations(arguments)]
        key = arguments.get(TOOL_KEY_FIELD, self.name)
        for field, program in (
            (RIPGREP_FILTER_FIELD, "rg"),
            (JSON_QUERY_FILTER_FIELD, "jaq"),
        ):
            value = arguments.get(field)
            if isinstance(value, str):
                invocations.append(
                    Invocation(f"{key}-filter", (program, value))
                )
                break
        return "".join(invocation.render() for invocation in invocations)

    def present(self, arguments, output):
        if self._supports_ansi_stripping or output.artifact_path is not None:
            return present_command_result(self.name, arguments, output)
        display_text = output.display_text
        if display_text is None:
            display_text = output.text
        return ResultPresentation("text", display_text)

    def present_compact(self, arguments, output, *, detail_path=None):
        if self._supports_ansi_stripping:
            presentation = present_command_result(
                self.name, arguments, output, compact=True
            )
        else:
            presentation = self.present(arguments, output)
        if presentation.kind == "text":
            if presentation.payload in (output.text, output.display_text):
                return _compact_tool_result(
                    self.name, arguments, output, detail_path
                )
            return ResultPresentation(
                "text", _safe_display_block(presentation.payload)
            )
        if presentation.kind == "error":
            return ResultPresentation(
                "error",
                safe_display_text(presentation.payload),
                safe_display_text(presentation.key, self.name),
                raw_paths=presentation.raw_paths,
            )
        if presentation.kind == "raw" and not self._supports_ansi_stripping:
            return _compact_tool_result(
                self.name, arguments, output, detail_path
            )
        return presentation


class AICallableTool(ToolDefinition, ToolOperation):
    """Tools whose registered definition and bound operation share a type."""


class SessionControlTool(AICallableTool):
    workspace_access = False
    background_allowed = False
    after_budget = True


def prepare_tool_result(
    tool, arguments, result, *, compact=False, detail_path=None
):
    """Route a result to the producer that owns its representation."""
    filtered = result.producer == FILTER_RESULT_PRODUCER
    rejected = result.producer == REJECTION_RESULT_PRODUCER
    if filtered or rejected:
        if compact and rejected:
            presentation = _rejected_result(tool.name, arguments, result)
        elif compact and not result.native:
            presentation = _reference_result(tool.name, result)
        else:
            presentation = present_command_result(
                tool.name, arguments, result, compact=compact
            )
        return presentation, command_model_output(arguments, result)
    try:
        if compact:
            presentation = tool.present_compact(
                arguments, result, detail_path=detail_path
            )
        else:
            presentation = tool.present(arguments, result)
    except Exception as error:
        log.exception("tool result presentation failed name=%s", tool.name)
        if compact:
            key = safe_display_text(arguments.get(TOOL_KEY_FIELD), tool.name)
            reason = safe_display_text(str(error), "details unavailable")
            presentation = ResultPresentation(
                "error",
                f"result display failed: {reason}\n"
                f"Full context: {detail_path or 'prefix.log'}",
                key,
            )
        else:
            presentation = ResultPresentation("text", result.text)
    return presentation, tool.model_output(arguments, result)


def _compact_tool_result(name, arguments, result, detail_path):
    detail_path = detail_path or "prefix.log"
    details = result.details
    if result.failed:
        key = safe_display_text(arguments.get(TOOL_KEY_FIELD), name)
        reason = tool_failure_summary(result) or "tool failed"
        if details is not None:
            results = details.get("results")
            if isinstance(results, list):
                failures = []
                for item in results:
                    if isinstance(item, dict) and item.get("error"):
                        server = safe_display_text(item.get("server"), "server")
                        detail = safe_display_text(item["error"])
                        failures.append(f"{server}: {detail}")
                if failures:
                    reason += "\n" + "\n".join(failures)
        reason += f"\nFull context: {detail_path}"
        return ResultPresentation("error", reason, key)
    lines = [f"Result: {name}"]
    if details is not None:
        if details.get("status") == "running":
            return ResultPresentation("empty")
        cwd = details.get("cwd")
        if isinstance(cwd, str):
            lines.append(f"Working directory: {safe_display_text(cwd)}")
        results = details.get("results")
        if isinstance(results, list):
            lines.append(f"Results available: {len(results)}")
    lines.append(f"Full context: {detail_path}")
    return ResultPresentation("markdown", "\n".join(lines))


def _rejected_result(name, arguments, result):
    rejection = result.details[REJECTED_TOOL_RESULT_KEY]
    exceeded = rejection["exceeded"]
    dimensions = ", ".join(safe_display_text(item) for item in exceeded)
    reason = "result exceeded " + (dimensions or "the expected limit")
    if result.failure_summary is not None:
        reason += f"; {safe_display_text(result.failure_summary)}"
    path = rejection.get("output_file")
    if path is not None:
        reason += f"; full output: {safe_display_text(path)}"
    key = safe_display_text(arguments.get(TOOL_KEY_FIELD), name)
    return ResultPresentation("error", reason, key)


def _reference_result(name, result):
    body = f"{escape(name)}: output retained"
    references = output_file_references(result.details)
    if references:
        body += f"\n{references}"
    if result.failed:
        status = result.details.get("status", "error")
        reason = _display_failure_reason(result, status)
        body += f"\n{escape(status)}: {escape(reason)}"
    return ResultPresentation("xml", f"<clive>{body}</clive>")


def present_command_result(name, arguments, result, *, compact=False):
    details = result.details
    if details is None or "status" not in details:
        return ResultPresentation("text", result.text)
    status = details["status"]
    if status == "running":
        return ResultPresentation("empty")
    if (
        details.get(OUTPUT_DISPLAY_FIELD) == OUTPUT_DISPLAY_REFERENCE
        or details.get("output_kind") == "binary"
    ):
        body = output_file_references(details)
        if result.failed:
            if compact:
                reason = _display_failure_reason(result, status)
                key = safe_display_text(arguments.get(TOOL_KEY_FIELD), name)
                shown_status = safe_display_text(status, "error")
            else:
                reason = _failure_reason(details, status)
                key = arguments.get(TOOL_KEY_FIELD, name)
                shown_status = status
            text = escape(f"{key}: {shown_status}: {reason}")
            body += f'\n<span color="#E06C75">{text}</span>'
        return ResultPresentation("xml", f"<clive>{body}</clive>")
    paths = (details.get("raw_output_path"), details.get("output_path"))
    raw_paths = tuple(path for path in paths if path is not None)
    if not result.failed:
        if raw_paths:
            return ResultPresentation(
                "raw", raw_paths[-1], raw_paths=raw_paths[:-1]
            )
        message = details.get("message")
        if message:
            return ResultPresentation("text", message)
        return ResultPresentation("empty")
    if compact:
        reason = _display_failure_reason(result, "")
    else:
        reason = _failure_reason(details, "")
    key = arguments.get(TOOL_KEY_FIELD, details.get("key", name))
    return ResultPresentation(
        "error", str(reason), str(key), raw_paths=raw_paths
    )


def _failure_reason(result, default):
    exit_code = result.get("exit_code")
    if result.get("status") == "failed" and exit_code is not None:
        return f"exit code {exit_code}"
    return result.get("reason") or result.get("error") or default


def _display_failure_reason(result, default):
    reason = safe_display_text(_failure_reason(result.details, default))
    if result.failure_summary is not None:
        detail = safe_display_text(result.failure_summary)
        reason += f": {detail}"
    return reason


def command_model_output(arguments, result):
    output_text = result.text
    if arguments.get(STRIP_ANSI_COLORS_FIELD, True) is False:
        return output_text
    controls = ("\x1b", "\x9b", "\r", "\b", r"\u", r"\r", r"\b")
    if not any(control in output_text for control in controls):
        return output_text
    try:
        value = json.loads(output_text)
    except TypeError, ValueError, RecursionError:
        return _without_terminal_controls(output_text)
    stripped = _without_terminal_controls(value)
    if stripped == value:
        return output_text
    return json.dumps(stripped, ensure_ascii=False)


def tool_failure_summary(result):
    if not result.failed:
        return None
    details = result.details
    if details is None:
        return safe_display_text(
            result.failure_summary or result.text, "tool failed"
        )
    if result.failure_summary is not None:
        if "status" in details:
            return _display_failure_reason(result, "tool failed")
        return safe_display_text(result.failure_summary, "tool failed")
    detail = (
        details.get("error") or details.get("reason") or details.get("message")
    )
    while isinstance(detail, dict):
        detail = (
            detail.get("error") or detail.get("reason") or detail.get("message")
        )
    if detail:
        return safe_display_text(detail, "tool failed")
    exit_code = details.get("exit_code")
    if type(exit_code) is int:
        return f"exit code {exit_code}"
    return safe_display_text(details.get("status"), "tool failed")


def shell_join(command):
    return " ".join(_safe_shell_argument(argument) for argument in command)


def _safe_shell_argument(argument):
    if argument:
        inspected = _CSI_SEQUENCE.sub("", argument)
        shown = safe_display_text(inspected, "structured argument omitted")
        if shown != inspected.strip():
            argument = shown
    if all(character.isprintable() for character in argument):
        return shlex.quote(argument)
    return json.dumps(argument, ensure_ascii=False)


def displayed_command(command):
    """What ran, with the executable named rather than located.

    argv[0] is an absolute path into the managed installation
    directory. It states where Clive put a tool, which is the same on
    every call and is not what the reader is checking the result
    against. Only the display is shortened; the executed argument list
    still carries the full path.
    """
    executable, *arguments = command
    return shlex.join([Path(executable).name, *arguments])

from pathlib import Path

from clive.clipboard import clipboard_contents
from clive.constants import COPY_TOOL_NAME
from clive.constants import OUTPUT_DISPLAY_FIELD
from clive.constants import OUTPUT_DISPLAY_REFERENCE
from clive.constants import PASTE_TOOL_NAME
from clive.output_artifacts import record_outputs
from clive.tool_expectation import expectation_schema
from clive.tools.result import ToolResult
from clive.tools.tool import AICallableTool
from clive.tools.tool import output_artifact_result
from clive.tools.tool import ResultPresentation
from clive.tools.tool import safe_display_text


class PasteTool(AICallableTool):
    background_allowed = False

    def __init__(self, clipboard, session_directory, *, max_bytes):
        super().__init__(
            PASTE_TOOL_NAME,
            "Read the system clipboard into a command-output file. Returns "
            "a file reference, never echoes the payload or changes the draft. "
            "Use only when the user requests clipboard access.",
            {
                "type": "object",
                "properties": {"expect": expectation_schema()},
                "required": ["expect"],
                "additionalProperties": False,
            },
        )
        self._clipboard = clipboard
        self._directory = Path(session_directory).resolve()
        self._max_bytes = max_bytes

    def capture(self, data, mime="text/plain"):
        contents = clipboard_contents(data, mime, max_bytes=self._max_bytes)
        artifacts = record_outputs(self._directory, contents)
        for artifact in artifacts:
            artifact[OUTPUT_DISPLAY_FIELD] = OUTPUT_DISPLAY_REFERENCE
        if len(artifacts) == 1:
            return artifacts[0]
        return {
            "status": "ok",
            "artifacts": artifacts,
            "bytes": sum(artifact["bytes"] for artifact in artifacts),
            OUTPUT_DISPLAY_FIELD: OUTPUT_DISPLAY_REFERENCE,
        }

    def from_dict(self, fields, inputs):
        if fields:
            msg = "paste does not accept arguments"
            raise ValueError(msg)
        return PasteTool(
            self._clipboard, self._directory, max_bytes=self._max_bytes
        )

    def execute(self, cancel, output_path=None):
        try:
            _check_cancelled(cancel)
            data, mime = self._clipboard.read()
            _check_cancelled(cancel)
            result = self.capture(data, mime)
            return output_artifact_result(ToolResult.from_details(result))
        except (OSError, RuntimeError, ValueError) as error:
            return ToolResult.error(str(error))

    def read(self):
        data, mime = self._clipboard.read()
        return self.capture(data, mime)


class CopyTool(AICallableTool):
    background_allowed = False

    def __init__(
        self,
        clipboard,
        root,
        *,
        max_bytes,
        text=None,
        path=None,
        mime="text/plain",
    ):
        super().__init__(
            COPY_TOOL_NAME,
            "Replace the system clipboard with text or a file's contents. "
            "Supply exactly one of text or path; to copy a pathname, use text. "
            "Use only when the user requests a clipboard write.",
            {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "path": {"type": "string", "minLength": 1},
                    "mime": {"type": "string", "minLength": 1},
                    "expect": expectation_schema(),
                },
                # Anthropic's Messages API rejects oneOf at the top level of
                # a tool schema, so "exactly one of text or path" is stated in
                # the description and enforced in from_dict().
                "required": ["expect"],
                "additionalProperties": False,
            },
        )
        self._clipboard = clipboard
        self._max_bytes = max_bytes
        self._directory = Path(root)
        self._text = text
        self._path = path
        self._mime = mime

    def invocations(self, arguments):
        shown = dict(arguments)
        if "text" in shown:
            text = shown.pop("text")
            shown["bytes"] = len(text.encode()) if isinstance(text, str) else 0
        return super().invocations(shown)

    def present_compact(self, arguments, output, *, detail_path=None):
        presentation = super().present_compact(
            arguments, output, detail_path=detail_path
        )
        if presentation.kind != "error":
            return presentation
        path = arguments.get("path")
        if not isinstance(path, str) or not path:
            return presentation
        shown = safe_display_text(path, "path omitted")
        if shown in presentation.payload:
            return presentation
        return ResultPresentation(
            "error",
            f"{presentation.payload}\nPath: {shown}",
            presentation.key,
            presentation.raw_paths,
        )

    def from_dict(self, fields, inputs):
        if fields.keys() - {"text", "path", "mime"}:
            msg = "unsupported copy arguments"
            raise ValueError(msg)
        if ("text" in fields) == ("path" in fields):
            msg = "copy requires exactly one of text or path"
            raise ValueError(msg)
        mime = fields.get("mime", "text/plain")
        if not isinstance(mime, str) or not mime:
            msg = "mime must be a non-empty string"
            raise ValueError(msg)
        text, path = fields.get("text"), fields.get("path")
        if "text" in fields and not isinstance(text, str):
            msg = "text must be a string"
            raise ValueError(msg)
        if "path" in fields and (not isinstance(path, str) or not path):
            msg = "path must be a non-empty string"
            raise ValueError(msg)
        return CopyTool(
            self._clipboard,
            inputs.cwd,
            max_bytes=self._max_bytes,
            text=text,
            path=path,
            mime=mime,
        )

    def execute(self, cancel, output_path=None):
        try:
            _check_cancelled(cancel)
            if self._text is not None:
                data = self._text.encode("utf-8")
            else:
                assert self._path is not None
                path = self._directory / Path(self._path).expanduser()
                with path.open("rb") as source:
                    data = source.read(self._max_bytes + 1)
            if len(data) > self._max_bytes:
                return ToolResult.error(f"copy exceeds {self._max_bytes} bytes")
            _check_cancelled(cancel)
            backend = self._clipboard.copy(data, self._mime)
            result = {
                "status": "ok",
                "bytes": len(data),
                "backend": backend,
                "cwd": str(self._directory),
                "message": f"Copied {len(data)} bytes to the clipboard.",
            }
            return ToolResult.from_details(result)
        except (OSError, RuntimeError, ValueError) as error:
            return ToolResult.error(str(error))


def _check_cancelled(cancel):
    if cancel.is_cancelled:
        message = "clipboard operation cancelled"
        raise RuntimeError(message)

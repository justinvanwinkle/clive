from threading import Lock

from clive.constants import STDERR_TOOL_NAME
from clive.tool_expectation import expectation_schema
from clive.tools.result import ToolResult
from clive.tools.tool import AICallableTool


class StderrTool(AICallableTool):
    def __init__(self, output, *, text=None, lock=None):
        super().__init__(
            STDERR_TOOL_NAME,
            "Write a progress update to Clive's stderr in one-shot (-p) mode. "
            "Use this before the final answer to keep updates out of stdout. "
            "Text is written verbatim, with a trailing newline if needed, "
            "and flushed immediately. Updates need not match the final "
            "response schema. Return final data in the normal final answer, "
            "not through this tool.",
            {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "minLength": 1},
                    "expect": expectation_schema(),
                },
                "required": ["text", "expect"],
                "additionalProperties": False,
            },
        )
        self._output = output
        self._lock = Lock() if lock is None else lock
        self._text = text

    def from_dict(self, fields, inputs):
        if fields.keys() != {"text"}:
            message = "stderr requires only text"
            raise ValueError(message)
        text = fields["text"]
        if not isinstance(text, str) or not text:
            message = "text must be a non-empty string"
            raise ValueError(message)
        return StderrTool(self._output, text=text, lock=self._lock)

    def execute(self, cancel, output_path=None):
        text = self._text
        assert text is not None
        with self._lock:
            if cancel.is_cancelled:
                return ToolResult.error("stderr update cancelled")
            try:
                self._output.write(text if text.endswith("\n") else text + "\n")
                self._output.flush()
            except (OSError, ValueError) as error:
                return ToolResult.error(f"stderr update failed: {error}")
        return ToolResult.from_details({"status": "ok"})

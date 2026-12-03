import json
from xml.sax.saxutils import escape

from clive.constants import RETENTION_TOOL_NAME
from clive.session.conversation import RetentionDecision
from clive.session.history import append_prefix_fragment
from clive.session.history import message_item
from clive.tools.result import ToolResult
from clive.tools.tool import ResultPresentation
from clive.tools.tool import safe_display_text
from clive.tools.tool import SessionControlTool
from clive.tools.tool import tool_failure_summary

_DESCRIPTION = (
    "Classify tool results listed in a recent-tool-call triage reminder. "
    "Every call must accompany an ordinary tool call or the turn's complete "
    "final response text; never return retention calls alone. KEEP preserves "
    "the raw result; prefer it for small inputs, source code, constraints, "
    "diagnostics, test failures, and other high-value data. SUMMARIZE "
    "replaces bulky or repetitive raw output with your durable summary."
)
_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "call_id": {"type": "string"},
        "disposition": {"type": "string", "enum": ["keep", "summarize"]},
        "summary": {
            "type": "string",
            "description": "Durable replacement; required for summarize.",
        },
    },
    "required": ["call_id", "disposition"],
    "additionalProperties": False,
}


class RetentionTool(SessionControlTool):
    def from_dict(self, fields, inputs):
        call_id, disposition = fields.get("call_id"), fields.get("disposition")
        summary = fields.get("summary")
        if (
            not isinstance(call_id, str)
            or not call_id
            or not isinstance(disposition, str)
            or not disposition
        ):
            message = "retention fields must be non-empty strings"
            raise ValueError(message)
        if disposition not in {"keep", "summarize"}:
            message = "disposition must be keep or summarize"
            raise ValueError(message)
        if disposition == "summarize" and (
            not isinstance(summary, str) or not summary
        ):
            message = "summary is required for summarize"
            raise ValueError(message)
        return RetentionTool(self._history, call_id, disposition, summary)

    def execute(self, cancel, output_path=None):
        return _apply(
            self._history, self._call_id, self._disposition, self._summary
        )

    def __init__(self, history, call_id=None, disposition=None, summary=None):
        super().__init__(
            RETENTION_TOOL_NAME, _DESCRIPTION, _INPUT_SCHEMA, requires_key=False
        )
        self._history = history
        self._call_id = call_id
        self._disposition = disposition
        self._summary = summary

    def render_invocation(self, arguments):
        if arguments.get("disposition") != "summarize":
            return ""
        summary = arguments.get("summary")
        if not isinstance(summary, str):
            return ""
        text = safe_display_text(summary, fallback="Retention summary omitted")
        return f"{text}\n"

    def present(self, arguments, output):
        del arguments
        if output.failed:
            return ResultPresentation(
                "error", tool_failure_summary(output), self.name
            )
        if output.details is not None and output.details.get("status") in {
            "keep",
            "summarize",
        }:
            return ResultPresentation("empty")
        return ResultPresentation(
            "error", "Invalid retention result", self.name
        )


def retention_reminder(entries):
    lines = [
        '<clive display="false">Recent tool calls to triage:',
        "call_id tool_name est_token_count",
    ]
    lines.extend(
        f"{escape(call_id)} {escape(name)} {token_count}"
        for call_id, name, token_count in entries
    )
    lines.extend((
        "Return retention calls alongside normal work in an ordinary tool",
        "call or the turn's complete final response text; never return",
        "only retention calls.",
        "</clive>",
    ))
    return "\n".join(lines)


def _apply(history, call_id, disposition, summary):
    row_id, target = history.find_output(call_id)
    if target is None:
        return ToolResult.error(f"unknown tool call_id {call_id!r}")
    record = {"call_id": call_id, "disposition": disposition}
    replacement = None
    if disposition == "summarize":
        record["summary"] = summary
        record["raw_result"] = "removed"
        # A journalled item is never mutated: threads share these dicts
        # without copying them, so a change has to arrive as a new item
        # under an edit row.
        replacement = dict(target)
        replacement["output"] = json.dumps(
            {"retained_tool_result": record}, separators=(",", ":")
        )
    text = escape(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
    durable = message_item(
        "developer", f'<clive retention="durable">{text}</clive>'
    )
    return ToolResult.from_details(
        {"status": disposition},
        durable=RetentionDecision(row_id, durable, replacement),
    )


def record_retention(history, prefix_log, decision):
    text = decision.item["content"][0]["text"]
    append_prefix_fragment(
        prefix_log, text.replace("<clive ", '<clive display="false" ', 1)
    )
    history.retain_output(decision)

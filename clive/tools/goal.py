from clive.constants import GOAL_BLOCKED_TURNS
from clive.constants import UPDATE_GOAL_TOOL_NAME
from clive.tools.result import ToolResult
from clive.tools.tool import ResultPresentation
from clive.tools.tool import SessionControlTool
from clive.tools.tool import tool_failure_summary

_STATUSES = ("complete", "blocked", "paused")


class UpdateGoalTool(SessionControlTool):
    def __init__(self, goals, *, status=None):
        super().__init__(
            UPDATE_GOAL_TOOL_NAME,
            "Stop the active goal. Use complete only after verifying every "
            "requirement against current evidence. Use blocked only if the "
            f"same obstacle has prevented progress for {GOAL_BLOCKED_TURNS} "
            "consecutive goal turns since starting or resuming and only the "
            "user or an external change can unblock you. Use paused only on "
            "explicit user request. Otherwise leave the goal active.",
            {
                "type": "object",
                "properties": {
                    "status": {"type": "string", "enum": list(_STATUSES)}
                },
                "required": ["status"],
                "additionalProperties": False,
            },
        )
        self._goals = goals
        self._status = status

    def from_dict(self, fields, inputs):
        if fields.keys() != {"status"} or fields["status"] not in _STATUSES:
            message = "Provide only status: complete, blocked, or paused"
            raise ValueError(message)
        return UpdateGoalTool(self._goals, status=fields["status"])

    def execute(self, cancel, output_path=None):
        try:
            return ToolResult(self._goals.update(self._status))
        except (OSError, ValueError) as error:
            return ToolResult.error(str(error))

    def present(self, arguments, output):
        if output.failed:
            reason = tool_failure_summary(output)
            return ResultPresentation("error", reason, self.name)
        return super().present(arguments, output)

import json
from typing import NamedTuple


class ToolResult(NamedTuple):
    text_override: str | None = None
    failed: bool = False
    artifact_path: str | None = None
    native: bool = False
    failure_summary: str | None = None
    producer: str | None = None
    details: dict | None = None
    model_content: list | None = None
    read_baselines: tuple = ()
    durable: dict | None = None
    display_text: str | None = None
    exit_code: int | None = None

    @property
    def text(self):
        if self.text_override is not None:
            return self.text_override
        if self.details is not None:
            return json.dumps(self.details)
        return ""

    @classmethod
    def from_details(cls, details, *, failed=False, **metadata):
        return cls(failed=failed, details=details, **metadata)

    @classmethod
    def error(cls, message):
        return cls.from_details(
            {"error": message}, failed=True, failure_summary=message
        )

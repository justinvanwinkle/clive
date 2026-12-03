import json
import re
from pathlib import Path

from clive.constants import JSON_OUTPUT_PROTOCOL
from clive.constants import RESPONSE_SCHEMA_NAME

_OUTPUT_PROTOCOL = re.compile(
    r"^## Output Protocol\s*\n.*?(?=^## |\Z)", re.MULTILINE | re.DOTALL
)


def load_response_format(name, schema_path):
    if schema_path is not None and name == "text":
        message = "--response-schema cannot be combined with text output"
        raise ValueError(message)
    if schema_path is None:
        return JsonResponse() if name == "json" else None
    schema = json.loads(
        Path(schema_path).expanduser().read_text(encoding="utf-8"),
        parse_constant=_invalid_json_constant,
    )
    if not isinstance(schema, dict):
        message = "response schema must be a JSON object"
        raise ValueError(message)
    return JsonResponse(schema)


class JsonResponse:
    """Hold a one-shot result until the complete session has succeeded."""

    def __init__(self, schema=None):
        self._schema = None if schema is None else json.dumps(schema)
        self._text = None

    @property
    def api_format(self):
        if self._schema is None:
            return {"type": "json_object"}
        return {
            "type": "json_schema",
            "name": RESPONSE_SCHEMA_NAME,
            "schema": json.loads(self._schema),
            "strict": True,
        }

    def system_prompt(self, prompt):
        if _OUTPUT_PROTOCOL.search(prompt):
            return _OUTPUT_PROTOCOL.sub(
                lambda _match: JSON_OUTPUT_PROTOCOL, prompt
            )
        return prompt.rstrip() + "\n\n" + JSON_OUTPUT_PROTOCOL

    def capture(self, response):
        outcome = response["outcome"]
        if outcome == "refused":
            message = "provider refused the structured response"
            raise ValueError(message)
        if outcome != "completed":
            message = "provider did not complete the structured response"
            raise ValueError(message)
        parts = []
        for item in response.get("output", ()):
            if item.get("type") != "message" or item.get("role") != "assistant":
                continue
            if item.get("phase") == "commentary":
                continue
            for content in item.get("content", ()):
                if content.get("type") == "output_text":
                    parts.append(content.get("text", ""))
        text = "".join(parts).strip()
        try:
            json.loads(text, parse_constant=_invalid_json_constant)
        except ValueError as error:
            message = f"final response is not valid JSON: {error}"
            raise ValueError(message) from error
        # Publish the validated original text, not a float-coercing re-encoding.
        self._text = text

    def publish(self, output):
        if self._text is None:
            message = "session ended without a final JSON response"
            raise ValueError(message)
        output.write(self._text + "\n")
        output.flush()


def _invalid_json_constant(value):
    message = f"non-JSON numeric constant: {value}"
    raise ValueError(message)

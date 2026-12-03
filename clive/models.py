import re

from clive.constants import CODEX_PROVIDER
from clive.constants import MODELS_TOOL_NAME
from clive.constants import OPENAI_CATALOG_PROVIDER
from clive.constants import SUPPRESSED_MODEL_PREFIXES
from clive.constants import SUPPRESSED_MODELS
from clive.tool_expectation import expectation_schema
from clive.tools.result import ToolResult
from clive.tools.tool import AICallableTool
from clive.tools.tool import ResultPresentation

_SNAPSHOT_SUFFIX = re.compile(r"-(?:\d{4}-\d{2}-\d{2}|\d{8}|\d{4}|latest)$")


class ModelsTool(AICallableTool):
    def __init__(self, listing, *, provider=None, include_all=False):
        super().__init__(
            MODELS_TOOL_NAME,
            "List models for configured providers without running a shell. "
            "Superseded, duplicate, and non-agent models are hidden by "
            "default; all=true includes them. "
            "Catalog entries do not certify account access or tool support. "
            'Examples: {"provider":"codex"}; {"all":true}.',
            {
                "type": "object",
                "properties": {
                    "provider": {
                        "type": "string",
                        "minLength": 1,
                        "description": "Configured provider; omit for all.",
                    },
                    "all": {"type": "boolean", "default": False},
                    "expect": expectation_schema(),
                },
                "required": ["expect"],
                "additionalProperties": False,
            },
        )
        self._listing = listing
        self._provider = provider
        self._include_all = include_all

    def from_dict(self, fields, inputs):
        if fields.keys() - {"provider", "all"}:
            message = "models accepts only provider and all"
            raise ValueError(message)
        provider = fields.get("provider")
        if "provider" in fields and (
            not isinstance(provider, str) or not provider
        ):
            message = "provider must be a non-empty string"
            raise ValueError(message)
        include_all = fields.get("all", False)
        if not isinstance(include_all, bool):
            message = "all must be a boolean"
            raise ValueError(message)
        return ModelsTool(
            self._listing, provider=provider, include_all=include_all
        )

    @property
    def discard_on_cancel(self):
        return True

    def execute(self, cancel, output_path=None):
        names = self._listing(
            self._provider, all=self._include_all, cancel=cancel
        )
        return ToolResult.from_details({"models": names})

    def present(self, arguments, output):
        details = output.details
        if details is not None and "models" in details:
            return ResultPresentation("text", "\n".join(details["models"]))
        return super().present(arguments, output)


def list_models(providers, provider=None, *, all=False):
    if provider is not None and provider not in providers:
        message = f"unsupported provider: {provider}"
        raise ValueError(message)
    selected = sorted(providers) if provider is None else (provider,)
    names = []
    for name in selected:
        for model in sorted(providers[name].model_names()):
            if all or not is_suppressed(name, model):
                names.append(f"{name}/{model}")
    return names


def is_suppressed(provider, model):
    if provider == CODEX_PROVIDER:
        provider = OPENAI_CATALOG_PROVIDER
    base = _SNAPSHOT_SUFFIX.sub("", model)
    return (
        f"{provider}/{model}" in SUPPRESSED_MODELS
        or f"{provider}/{base}" in SUPPRESSED_MODELS
        or f"{provider}/{model}".startswith(SUPPRESSED_MODEL_PREFIXES)
    )

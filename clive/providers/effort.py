import re

from clive.constants import CALL_EFFORT_LEVELS
from clive.constants import CODEX_PROVIDER
from clive.constants import META_REASONING_MODELS
from clive.constants import NATIVE_EFFORT_LEVELS
from clive.constants import OPENAI_FULL_REASONING_MODELS
from clive.constants import OPENAI_STANDARD_REASONING_MODELS
from clive.constants import XAI_REASONING_DISABLED_MODELS
from clive.constants import XAI_REASONING_EFFORTS
from clive.providers.codex_model import split_codex_model


def resolve_effort(provider, model, requested, *, protocol=None, metadata=None):
    """Resolve public effort to an adapter setting, or omit the control."""
    supported = supported_efforts(
        provider, model, protocol=protocol, metadata=metadata
    )
    return closest_effort(requested, supported)


def closest_effort(requested, supported):
    """Choose the nearest level, preferring the lower level on ties."""
    if requested not in CALL_EFFORT_LEVELS:
        message = f"unsupported call effort: {requested!r}"
        raise ValueError(message)
    if not supported:
        return None
    requested_rank = NATIVE_EFFORT_LEVELS.index(requested)
    return min(
        supported,
        key=lambda level: (
            abs(NATIVE_EFFORT_LEVELS.index(level) - requested_rank),
            NATIVE_EFFORT_LEVELS.index(level),
        ),
    )


def requires_between_tools_for_none(model):
    return "sonnet-5-5" in model.lower().replace(".", "-")


def anthropic_thinking_mode(model):
    """Return the verified Anthropic thinking protocol for a model family."""
    name = model.lower().replace(".", "-")
    if re.search(
        r"(?:opus-4-[678]|opus-5|sonnet-4-6|sonnet-5|haiku-5|fable-5|mythos-5)",
        name,
    ):
        return "adaptive"
    if re.search(r"(?:claude-3-7-sonnet|claude-(?:opus|sonnet)-4)", name):
        return "budget"
    return None


def supported_efforts(provider, model, *, protocol=None, metadata=None):
    # Model-specific provider evidence takes precedence over generic catalogs.
    if provider == CODEX_PROVIDER:
        model, _ = split_codex_model(model)
    if provider == "xai":
        if model in XAI_REASONING_DISABLED_MODELS:
            return ()
        allowed = XAI_REASONING_EFFORTS.get(model)
        if allowed is not None:
            return tuple(
                level for level in NATIVE_EFFORT_LEVELS if level in allowed
            )
    if provider in {"codex", "openai"}:
        if model in OPENAI_STANDARD_REASONING_MODELS:
            return CALL_EFFORT_LEVELS[1:]
        if model in OPENAI_FULL_REASONING_MODELS:
            return CALL_EFFORT_LEVELS
    if provider == "meta" and model in META_REASONING_MODELS:
        # Full's upper tiers are documented directly. Its lower tiers follow
        # the Wonder family contract and the published integration table.
        return NATIVE_EFFORT_LEVELS[1:]
    if provider == "anthropic" or protocol == "anthropic":
        mode = anthropic_thinking_mode(model)
        if mode == "adaptive":
            name = model.lower().replace(".", "-")
            supported = CALL_EFFORT_LEVELS
            if "fable-5" in name or "mythos-5" in name or "opus-5-5" in name:
                supported = supported[1:]
            if "opus-4-6" in name or "sonnet-4-6" in name:
                supported = tuple(x for x in supported if x != "xhigh")
            return supported
        if mode == "budget":
            return CALL_EFFORT_LEVELS
    if metadata is not None:
        if metadata.get("reasoning") is False:
            return ()
        supported = []
        for option in metadata.get("reasoning_options", ()):
            if option.get("type") == "effort":
                supported.extend(
                    level
                    for level in option.get("values", ())
                    if level in NATIVE_EFFORT_LEVELS
                )
        if supported:
            return tuple(supported)
    message = (
        f"reasoning capabilities are unknown for {provider}/{model}; "
        "the model catalog must declare supported effort levels"
    )
    raise ValueError(message)

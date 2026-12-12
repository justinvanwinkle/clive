import pytest

from clive.constants import CALL_EFFORT_LEVELS
from clive.providers.effort import anthropic_thinking_mode
from clive.providers.effort import resolve_effort


@pytest.mark.parametrize("requested", CALL_EFFORT_LEVELS)
@pytest.mark.parametrize("provider", ["codex", "openai"])
@pytest.mark.parametrize(
    "model",
    [
        "gpt-6-astra",
        "gpt-6.1-sol",
        "gpt-6.2-astra",
        "gpt-6.2-sol",
        "gpt-6.3-astra",
    ],
)
def test_always_reasoning_gpt_maps_none_to_low(provider, model, requested):
    expected = "low" if requested == "none" else requested
    assert resolve_effort(provider, model, requested) == expected


@pytest.mark.parametrize("requested", CALL_EFFORT_LEVELS)
def test_luna_preserves_native_effort(requested):
    assert resolve_effort("codex", "gpt-6-luna", requested) == requested


@pytest.mark.parametrize("requested", CALL_EFFORT_LEVELS)
def test_modern_sonnet_preserves_native_effort(requested):
    assert (
        resolve_effort("anthropic", "claude-sonnet-5-5", requested) == requested
    )


@pytest.mark.parametrize(
    ("model", "requested", "expected"),
    [
        ("grok-4.7", "none", "minimal"),
        ("grok-4.3", "none", "none"),
        ("grok-4.7", "max", "xhigh"),
        ("grok-4.3", "max", "xhigh"),
        ("grok-build-0.1", "max", None),
        ("grok-build-0.1", "none", None),
    ],
)
def test_xai_uses_model_specific_levels(model, requested, expected):
    assert resolve_effort("xai", model, requested) == expected


def test_fable_maps_none_to_lowest_supported_effort():
    assert resolve_effort("anthropic", "claude-fable-5-1", "none") == "low"


@pytest.mark.parametrize("requested", CALL_EFFORT_LEVELS)
@pytest.mark.parametrize("model", ["muse-wonder-1.0", "muse-wonder-full-1.0"])
def test_wonder_maps_none_to_minimal(model, requested):
    expected = "minimal" if requested == "none" else requested
    assert resolve_effort("meta", model, requested) == expected


@pytest.mark.parametrize("model", ["claude-opus-4-6", "claude-sonnet-4-6"])
def test_claude46_preserves_max_and_rounds_xhigh_down(model):
    assert resolve_effort("anthropic", model, "max") == "max"
    assert resolve_effort("anthropic", model, "xhigh") == "high"


def test_opus45_uses_legacy_budget_thinking():
    assert anthropic_thinking_mode("claude-opus-4-5-20251101") == "budget"


def test_opus55_maps_none_to_lowest_always_on_effort():
    assert resolve_effort("anthropic", "claude-opus-5-5", "none") == "low"


def test_catalog_effort_options_control_generic_provider():
    metadata = {
        "reasoning": True,
        "reasoning_options": [{"type": "effort", "values": ["low", "high"]}],
    }
    assert resolve_effort("custom", "m", "none", metadata=metadata) == "low"
    assert resolve_effort("custom", "m", "medium", metadata=metadata) == "low"
    assert resolve_effort("custom", "m", "max", metadata=metadata) == "high"


def test_nonreasoning_model_omits_effort():
    assert (
        resolve_effort("custom", "m", "max", metadata={"reasoning": False})
        is None
    )


def test_unknown_capabilities_fail_without_guessing_wire_values():
    with pytest.raises(ValueError, match="capabilities are unknown"):
        resolve_effort("custom", "m", "high", metadata={"reasoning": True})


def test_native_minimal_is_not_a_public_call_level():
    with pytest.raises(ValueError, match="unsupported call effort"):
        resolve_effort("codex", "gpt-6-luna", "minimal")

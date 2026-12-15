import pytest

from clive.configuration import load_config
from clive.model_aliases import resolve_aliases


def test_speed_aliases_follow_overrides(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('model_aliases.astra = "codex/new"')
    with load_config(path, workspace=tmp_path) as config:
        aliases = config.model_aliases
        assert aliases["astra-fast"] == "codex/new@fast"
        assert aliases["astra-ultrafast"] == "codex/new@ultrafast"


def test_tier_alias_preserves_non_codex_override():
    aliases = {"quick": "family@fast", "family": "other/model"}
    assert resolve_aliases(aliases, {"other"})["quick"] == "other/model"


def test_alias_chains_resolve_to_qualified_models():
    aliases = {
        "frontier": "astra",
        "astra": "codex/gpt-6-astra",
        "utility": "sonnet",
        "sonnet": "anthropic/claude-sonnet-5-5",
        "cheap": "luna",
        "luna": "codex/gpt-6-luna",
    }

    resolved = resolve_aliases(aliases, {"codex", "anthropic"})

    assert resolved == {
        "frontier": "codex/gpt-6-astra",
        "astra": "codex/gpt-6-astra",
        "utility": "anthropic/claude-sonnet-5-5",
        "sonnet": "anthropic/claude-sonnet-5-5",
        "cheap": "codex/gpt-6-luna",
        "luna": "codex/gpt-6-luna",
    }
    assert aliases["frontier"] == "astra"


def test_alias_chain_does_not_depend_on_recursion_limit():
    aliases = {f"alias{i}": f"alias{i + 1}" for i in range(1500)}
    aliases["alias1500"] = "codex/model"

    resolved = resolve_aliases(aliases, {"codex"})

    assert resolved["alias0"] == "codex/model"
    assert resolved["alias1500"] == "codex/model"


@pytest.mark.parametrize(
    ("aliases", "error", "message"),
    [
        ({"bad/name": "codex/model"}, ValueError, "invalid name"),
        ({"1alias": "codex/model"}, ValueError, "invalid name"),
        ({42: "codex/model"}, ValueError, "invalid name"),
        ({"frontier": 42}, TypeError, "must be a string"),
        ({"frontier": ""}, ValueError, "unknown alias"),
        ({"frontier": "unknown"}, ValueError, "unknown alias.*unknown"),
        ({"frontier": "codex/"}, ValueError, "PROVIDER/MODEL"),
        ({"frontier": "codex/   "}, ValueError, "PROVIDER/MODEL"),
        ({"frontier": "/model"}, ValueError, "PROVIDER/MODEL"),
        ({"frontier": "missing/model"}, ValueError, "unsupported provider"),
        ({"frontier": "frontier"}, ValueError, "cycle.*frontier.*frontier"),
        (
            {"frontier": "astra", "astra": "frontier"},
            ValueError,
            "cycle.*frontier.*astra.*frontier",
        ),
    ],
)
def test_invalid_alias_reports_configuration_context(aliases, error, message):
    with pytest.raises(error, match=f"model_aliases.*{message}"):
        resolve_aliases(aliases, {"codex"})


def test_unknown_target_reports_full_alias_chain():
    aliases = {"frontier": "astra", "astra": "missing"}

    with pytest.raises(ValueError, match="frontier -> astra -> missing"):
        resolve_aliases(aliases, {"codex"})


def test_empty_alias_map_is_valid():
    assert resolve_aliases({}, {"codex"}) == {}

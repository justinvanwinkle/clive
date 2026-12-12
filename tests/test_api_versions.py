import pytest

from clive.configuration import load_config


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("quotas.agy_api_version", '"../other"'),
        ("quotas.xai_api_version", '"v2?foo"'),
        ("anthropic.api_version", '""'),
        ("anthropic.oauth_beta", '"bad\\nheader"'),
        ("anthropic.beta", '["one", ""]'),
        ("codex.responses_beta", '"bad token"'),
        ("transport.websocket_responses_beta", '"bad\\rheader"'),
        ("mcp.protocol_version", '""'),
        ("mcp.openai.protocol_version", '" "'),
    ],
)
def test_invalid_api_version_rejected_at_load(tmp_path, key, value):
    path = tmp_path / "config.toml"
    path.write_text(f"{key} = {value}")
    with pytest.raises(ValueError, match=key):
        load_config(path, workspace=tmp_path)

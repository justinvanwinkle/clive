import pytest

from clive.app import _configured_ais
from clive.app import _create_provider
from clive.app import _select_model
from clive.auth import NotAuthenticated
from clive.configuration import load_config
from clive.models import list_models
from clive.providers.general import ApiKeyAuth
from clive.providers.xai_auth import XaiAuth


def configured(tmp_path, text=""):
    path = tmp_path / "clive.toml"
    path.write_text(text)
    with load_config(path, workspace=tmp_path) as config:
        return config


def test_xai_subscription_is_default_without_paid_fallback(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XAI_API_KEY", "paid-key-must-not-be-used")
    config = configured(tmp_path, 'provider = "xai"\n')
    provider = _create_provider(config, "xai")
    with provider.client(system_prompt="") as client:
        assert isinstance(client.auth, XaiAuth)
        assert client.auth.billing_mode == "subscription"
        assert client.provider == "xai"
        assert client.model == config.xai.model
        assert client.supports_tools
        assert not client.auth.is_authenticated
        with pytest.raises(NotAuthenticated):
            client.auth.valid_api_key()


def test_xai_explicit_api_key_mode_uses_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("XAI_API_KEY", "test-api-key")
    config = configured(tmp_path, '[xai]\nauthentication = "api_key"\n')
    with _create_provider(config, "xai").client(system_prompt="") as client:
        assert isinstance(client.auth, ApiKeyAuth)
        assert client.auth.billing_mode == "metered"
        assert client.auth.valid_api_key() == "test-api-key"


def test_xai_model_selection_updates_primary_and_client(tmp_path):
    config = configured(tmp_path)
    selected = _select_model(config, "xai/grok-selected")
    assert selected.provider == "xai"
    assert selected.model == "grok-selected"
    assert _configured_ais(config, selected)[0]["model"] == "grok-selected"
    provider = _create_provider(config, selected.provider)
    with provider.client(model=selected.model, system_prompt="") as client:
        assert client.model == "grok-selected"
    assert config.xai.model != "grok-selected"


class Catalog:
    def models(self, provider, fallback):
        if provider == "private-catalog":
            return (fallback,)
        if provider == "xai" and fallback is None:
            return ("grok-new-agent",)
        message = f"unexpected catalog selection: {provider}/{fallback}"
        raise ValueError(message)


def test_xai_model_listing_uses_shared_catalog_without_auth(tmp_path):
    config = configured(tmp_path)
    provider = _create_provider(config, "xai", catalog=Catalog())
    assert list_models({"xai": provider}) == ["xai/grok-new-agent"]


def test_existing_dynamic_xai_configuration_preserves_selection(tmp_path):
    config = configured(
        tmp_path,
        'provider = "xai"\n[providers.xai]\n'
        'protocol = "openai-chat"\n'
        'endpoint = "https://private.example/chat/completions"\n'
        'catalog = "private-catalog"\nmodel = "private-model"\n'
        'api_key = "private-key"\n',
    )
    assert config.providers.xai.model == "private-model"
    selected = _select_model(config, "xai/private-selected")
    assert selected.model == "private-selected"
    assert _configured_ais(config, selected)[0]["model"] == "private-selected"
    provider = _create_provider(
        config,
        selected.provider,
        catalog=Catalog(),
        catalog_fallback=selected.model,
    )
    assert list_models({"xai": provider}) == ["xai/private-selected"]
    with provider.client(model=selected.model, system_prompt="") as client:
        assert client.model == "private-selected"
        assert client.auth.billing_mode == "metered"
        assert client.auth.valid_api_key() == "private-key"


@pytest.mark.parametrize("authentication", ["", "oauth", "automatic"])
def test_xai_invalid_authentication_rejected(tmp_path, authentication):
    with pytest.raises(ValueError, match=r"xai\.authentication"):
        configured(tmp_path, f'[xai]\nauthentication = "{authentication}"\n')


@pytest.mark.parametrize(
    "setting",
    [
        "login_timeout_seconds",
        "request_timeout_seconds",
        "refresh_margin_seconds",
        "poll_interval_seconds",
    ],
)
@pytest.mark.parametrize("value", [0, -1])
def test_xai_nonpositive_oauth_limits_rejected(tmp_path, setting, value):
    with pytest.raises(ValueError, match=rf"xai\.oauth\.{setting}"):
        configured(tmp_path, f"[xai.oauth]\n{setting} = {value}\n")


@pytest.mark.parametrize("field", ["endpoint", "model", "reasoning_effort"])
def test_xai_empty_settings_rejected(tmp_path, field):
    with pytest.raises(ValueError, match=rf"xai\.{field}"):
        configured(tmp_path, f'[xai]\n{field} = ""\n')

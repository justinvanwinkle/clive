import io
import json
import os
import re
import sys
from contextlib import redirect_stdout
from datetime import datetime
from datetime import UTC
from pathlib import Path

import pytest

from clive.app import _create_model_client
from clive.app import _create_provider
from clive.app import _find_session_directory
from clive.app import _install_tools
from clive.app import _restart_process
from clive.app import _resume_command
from clive.app import _resume_session_lease
from clive.app import _select_model
from clive.app import _without_resume
from clive.app import create_session_directory
from clive.app import main
from clive.app import require_free_threading
from clive.app import SessionInUseError
from clive.app import SessionLease
from clive.configuration import Config
from clive.configuration import ConfigView
from clive.configuration import load_config
from clive.configuration import provider_names
from clive.constants import PYTHON_LOG_FILENAME
from clive.digests import content_digest
from clive.input_history import InputHistory
from clive.output_artifacts import write_output
from clive.providers.client import LLMClient
from clive.quotas import QuotaObservation
from clive.quotas import QuotaResult
from clive.quotas import ResetCredits
from clive.session import rendering
from clive.session.history import restore_restart_history
from clive.session.journal import HistoryStore
from clive.worker_thread import Shutdown

PARTIAL_STARTUP_CONFIG = """\
session_root = "sessions"

[tools]
enabled = false

[[ai.secondary]]
name = "reviewer"
provider = "codex"
model = "review-model"
"""


class TerminalOutput(io.StringIO):
    def isatty(self):
        return True


def config_view(config):
    with config as conf:
        return conf


@pytest.fixture
def shutdown():
    with Shutdown() as owner:
        yield owner


@pytest.fixture
def interactive_cli(tmp_path, monkeypatch):
    config = tmp_path / "clive.toml"
    config.write_text('session_root = "sessions"\n')

    def prepare(*arguments, input_text="/exit\n"):
        monkeypatch.setattr(
            sys, "argv", ["clive", "--config", str(config), *arguments]
        )
        monkeypatch.setattr(sys, "stdin", io.StringIO(input_text))
        return config

    return prepare


def write_project_config(workspace, text):
    path = workspace / ".clive" / ".clive.toml"
    path.parent.mkdir(parents=True)
    path.write_text(text)
    return path


def test_config_is_composed_from_explicit_sections(tmp_path):
    config = load_config(None, workspace=tmp_path)
    conf = config_view(config)

    assert isinstance(config, Config)
    assert conf.provider == "codex"
    assert conf.tools.enabled
    assert conf.tools.max_rounds == 0
    assert conf.subagents.max_tool_rounds == 0
    assert conf.tools.max_background_jobs == 128
    assert conf.tools.install_timeout_seconds == 600
    assert conf.undo.max_bytes == 10 * 1024 * 1024
    assert conf.typescript.bun_version == "1.3.14"
    assert conf.typescript.install_timeout_seconds == 120
    assert conf.rust.analyzer_version == "2026-08-17.4"
    assert conf.rust.install_timeout_seconds == 120
    assert conf.go.go_version == "1.26.6"
    assert conf.go.gopls_version == "0.23.0"
    assert conf.go.install_timeout_seconds == 300
    assert conf.display.pygments_style == "one-dark"
    assert conf.timeouts.git_status_seconds == 1
    assert conf.timeouts.cache_upgrade_seconds == 270


@pytest.mark.parametrize("enabled", [True, False])
def test_xai_enable_setting_controls_available_providers(tmp_path, enabled):
    path = tmp_path / "clive.toml"
    path.write_text(f"[xai]\nenabled = {str(enabled).lower()}\n")
    conf = config_view(load_config(path, workspace=tmp_path))

    assert ("xai" in provider_names(conf)) == enabled
    assert "codex" in provider_names(conf)


def test_default_subagent_limit_is_64_and_can_be_overridden(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("")
    conf = config_view(load_config(path, workspace=tmp_path))
    assert conf.subagents.max_active == 64
    assert conf.tools.max_background_jobs >= conf.subagents.max_active

    path.write_text("[subagents]\nmax_active = 8\n")
    overridden = config_view(load_config(path, workspace=tmp_path))
    assert overridden.subagents.max_active == 8


def test_config_context_pins_a_dot_notation_view(tmp_path):
    config = load_config(None, workspace=tmp_path)

    with config as conf:
        assert isinstance(conf, ConfigView)
        assert conf.tools.enabled
        assert conf.display.waiting.revival_seconds > 0
        with pytest.raises(AttributeError):
            _ = conf.tools.unknown


def test_config_view_dot_notation_and_subscription():
    view = ConfigView({"a": 1, "nested": {"b": 2}})
    assert view.a == 1
    assert view["a"] == 1
    assert view.nested.b == 2
    assert view["nested"]["b"] == 2
    assert view.nested["b"] == 2
    assert view["nested"].b == 2
    assert view.as_dict() == {"a": 1, "nested": {"b": 2}}
    with pytest.raises(AttributeError):
        _ = view.missing
    with pytest.raises(KeyError):
        _ = view["missing"]
    with pytest.raises(AttributeError):
        _ = view._private
    with pytest.raises(KeyError):
        _ = view["_private"]


def test_config_snapshot_is_detached_from_inputs_and_exports():
    source = {"nested": {"values": [{"enabled": True}]}}
    view = ConfigView(source)
    source["nested"]["values"][0]["enabled"] = False
    view.nested.values[0]["enabled"] = False
    view.as_dict()["nested"]["values"].clear()

    assert view.nested.values == [{"enabled": True}]


def test_child_config_rejects_unknown_keys(tmp_path):
    path = tmp_path / "clive.toml"
    path.write_text("[tools]\nshell_timout_seconds = 10\n")

    with pytest.raises(ValueError, match=r"tools\.shell_timout_seconds"):
        load_config(path, workspace=tmp_path)


def test_config_accepts_a_pygments_style(tmp_path):
    path = tmp_path / "clive.toml"
    path.write_text('[display]\npygments_style = "monokai"\n')

    assert config_view(load_config(path)).display.pygments_style == "monokai"


def test_activity_frame_interval_defaults_and_accepts_override(tmp_path):
    path = tmp_path / "clive.toml"
    path.write_text("")
    assert config_view(load_config(path)).display.activity_frame_seconds == 0.25

    path.write_text("[display]\nactivity_frame_seconds = 0.4\n")
    assert config_view(load_config(path)).display.activity_frame_seconds == 0.4


@pytest.mark.parametrize("value", ["0.0", "-0.1", "nan", "inf", "-inf"])
def test_activity_frame_interval_rejects_nonpositive_or_nonfinite(
    tmp_path, value
):
    path = tmp_path / "clive.toml"
    path.write_text(f"[display]\nactivity_frame_seconds = {value}\n")

    with pytest.raises(
        ValueError,
        match=r"display\.activity_frame_seconds must be finite and positive",
    ):
        load_config(path)


def test_config_rejects_an_unknown_pygments_style(tmp_path):
    path = tmp_path / "clive.toml"
    path.write_text('[display]\npygments_style = "not-a-style"\n')

    with pytest.raises(ValueError, match="unknown Pygments style"):
        load_config(path)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('[tools]\nenabled = "yes"\n', "tools.enabled must be bool"),
        (
            "[display.waiting]\nquiet_seconds = 1\n",
            "display.waiting.quiet_seconds must be float, got int",
        ),
        (
            '[display.waiting]\nbaseline_rgb = ["0"]\n',
            "display.waiting.baseline_rgb elements must be int",
        ),
    ],
)
def test_child_config_rejects_type_changes(tmp_path, text, message):
    path = tmp_path / "clive.toml"
    path.write_text(text)

    with pytest.raises(TypeError, match=message):
        load_config(path, workspace=tmp_path)


@pytest.mark.parametrize("cache_home", [None, "", "relative", "absolute"])
@pytest.mark.parametrize("config_text", [None, 'session_root = ""\n'])
def test_default_session_root_uses_xdg_cache(
    tmp_path, monkeypatch, cache_home, config_text
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))
    if cache_home is None:
        monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    else:
        value = (
            str(tmp_path / "cache") if cache_home == "absolute" else cache_home
        )
        monkeypatch.setenv("XDG_CACHE_HOME", value)
    if config_text is not None:
        path = tmp_path / "config" / "clive" / "clive.toml"
        path.parent.mkdir(parents=True)
        path.write_text(config_text)

    root = config_view(load_config(None, workspace=tmp_path)).session_root
    expected = tmp_path / ("cache" if cache_home == "absolute" else ".cache")
    assert root == expected / "clive"
    directory = create_session_directory(root)
    assert directory.is_dir()
    code = directory.name.split("_")[1]
    assert _find_session_directory(root, code) == directory


def test_default_config_loads_from_xdg_config_home(tmp_path, monkeypatch):
    path = tmp_path / "config" / "clive" / "clive.toml"
    path.parent.mkdir(parents=True)
    path.write_text('[codex]\nmodel = "xdg-model"\n')
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))

    assert config_view(load_config(None)).codex.model == "xdg-model"


def test_default_config_falls_back_to_dot_config(tmp_path, monkeypatch):
    path = tmp_path / ".config" / "clive" / "clive.toml"
    path.parent.mkdir(parents=True)
    path.write_text('[codex]\nmodel = "home-model"\n')
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))

    assert config_view(load_config(None)).codex.model == "home-model"


@pytest.mark.parametrize("session_root", ["../sessions", "~/clive-sessions"])
def test_config_resolves_relative_and_home_session_roots(
    tmp_path, session_root
):
    path = tmp_path / "config" / "clive.toml"
    path.parent.mkdir()
    path.write_text(f'session_root = "{session_root}"\n')

    config = load_config(path)
    conf = config_view(config)

    expected = (
        tmp_path / "sessions"
        if session_root.startswith("..")
        else Path.home() / "clive-sessions"
    )
    assert conf.session_root == expected


def test_user_config_recursively_overrides_defaults(tmp_path):
    path = tmp_path / "clive.toml"
    path.write_text(
        "[display]\ncolor = false\n"
        '[codex]\nmodel = "test-model"\n'
        "[codex.oauth]\ncallback_port = 9876\n"
    )

    config = load_config(path)
    conf = config_view(config)

    assert conf.codex.model == "test-model"
    assert conf.codex.oauth.callback_port == 9876
    assert conf.codex.oauth.issuer == "https://auth.openai.com"
    assert not conf.display.color


def test_python_defaults_to_ty_and_ruff(tmp_path):
    conf = config_view(load_config(None, workspace=tmp_path))

    assert conf.python.command == ["ty", "server"]
    assert conf.python.servers == [
        {
            "name": "ruff",
            "command": ["ruff", "server"],
            "diagnostics_kind": "pull",
        }
    ]


def test_command_line_model_overrides_provider_and_model(tmp_path):
    config = config_view(load_config(None, workspace=tmp_path))

    overridden = _select_model(config, "anthropic/claude-test")

    assert overridden.provider == "anthropic"
    assert overridden.model == "claude-test"


def test_command_line_model_alias_uses_configured_target(tmp_path):
    path = tmp_path / "clive.toml"
    path.write_text(
        '[model_aliases]\nastra = "codex/gpt-6-astra"\n'
        'opus = "anthropic/claude-opus-5"\n'
        'luna = "codex/gpt-5.6-luna"\n'
        'gemini-flash = "google/gemini-3.8-flash"\n'
        '[providers.google]\nprotocol = "openai-chat"\n'
        'endpoint = "https://example.test/chat/completions"\n'
        'model = "gemini-default"\n'
        'api_key_env = ["CLIVE_TEST_API_KEY"]\n'
    )
    config = config_view(load_config(path, workspace=tmp_path))

    selected = _select_model(config, "opus")

    assert selected.provider == "anthropic"
    assert selected.model == "claude-opus-5"
    assert _select_model(config, "astra") == ("codex", "gpt-6-astra")
    assert _select_model(config, "luna") == ("codex", "gpt-5.6-luna")
    flash = _select_model(config, "gemini-flash")
    assert flash.provider == "google"
    assert flash.model == "gemini-3.8-flash"
    assert config.providers.google.model == "gemini-default"
    assert config.provider == "codex"


def test_model_aliases_merge_across_configuration_layers(tmp_path):
    user = tmp_path / "user.toml"
    user.write_text('[model_aliases]\nsol = "codex/gpt-5.6-sol"\n')
    write_project_config(
        tmp_path,
        '[model_aliases]\nsol = "codex/gpt-6-sol"\n'
        'opus = "anthropic/claude-opus-5"\n',
    )

    config = config_view(load_config(user, workspace=tmp_path))

    assert config.model_aliases.sol == "codex/gpt-6-sol"
    assert config.model_aliases.opus == "anthropic/claude-opus-5"


def test_model_context_windows_merge_across_configuration_layers(tmp_path):
    user_path = tmp_path / "user.toml"
    user_path.write_text(
        "[models.context_windows]\n"
        '"codex/gpt-6.1-sol" = 1048576\n'
        '"anthropic/claude-test" = 200000\n'
    )
    write_project_config(
        tmp_path, '[models.context_windows]\n"codex/gpt-6.1-sol" = 2097152\n'
    )

    config = config_view(load_config(user_path, workspace=tmp_path))

    assert config.models.context_windows["codex/gpt-6.1-sol"] == 2097152
    assert config.models.context_windows["anthropic/claude-test"] == 200000


@pytest.mark.parametrize(
    ("model_key", "value", "error", "message"),
    [
        ("codex/model", "0", ValueError, "must be a positive int"),
        ("codex/model", "-1", ValueError, "must be a positive int"),
        ("codex/model", "true", TypeError, "must be a positive int"),
        ("codex/model", "1.5", TypeError, "must be a positive int"),
        ("bad-key", "1024", ValueError, "PROVIDER/MODEL"),
        ("missing/model", "1024", ValueError, "unsupported provider"),
    ],
)
def test_model_context_window_config_rejects_invalid_entries(
    tmp_path, model_key, value, error, message
):
    path = tmp_path / "clive.toml"
    path.write_text(f'[models.context_windows]\n"{model_key}" = {value}\n')

    with pytest.raises(error, match=message):
        load_config(path, workspace=tmp_path)


def test_provider_context_window_resolves_lazily_after_model_changes(tmp_path):
    path = tmp_path / "clive.toml"
    path.write_text(
        '[anthropic]\nmodel = "first"\n'
        "[models.context_windows]\n"
        '"anthropic/first" = 1000\n'
        '"anthropic/second" = 2000\n'
    )
    config = config_view(load_config(path, workspace=tmp_path))

    class Catalog:
        def __init__(self):
            self.requests = []

        def context_window(self, provider, model):
            self.requests.append((provider, model))
            return 3000

    catalog = Catalog()
    provider = _create_provider(config, "anthropic", catalog=catalog)
    with provider.client(system_prompt="prefix") as client:
        assert catalog.requests == []
        assert client.context_window == 1000

        client.set_model("second")
        assert client.context_window == 2000

        child = client.fork(model="third", reasoning_effort=None)
        assert child.model == "third"
        assert child.context_window == 3000

    assert catalog.requests == [("anthropic", "third")]


def test_provider_context_window_uses_catalog_after_override_lookup(tmp_path):
    path = tmp_path / "clive.toml"
    path.write_text('[anthropic]\nmodel = "claude-test"\n')
    config = config_view(load_config(path, workspace=tmp_path))

    class Catalog:
        def context_window(self, provider, model):
            assert (provider, model) == ("anthropic", "claude-test")
            return 128000

    provider = _create_provider(config, "anthropic", catalog=Catalog())
    with provider.client(system_prompt="") as client:
        assert client.context_window == 128000


def test_provider_context_window_resolves_custom_catalog_alias(tmp_path):
    path = tmp_path / "clive.toml"
    path.write_text(
        "[providers.vendor]\n"
        'protocol = "openai-chat"\n'
        'endpoint = "https://example.test/chat/completions"\n'
        'model = "vendor-model"\n'
        'api_key = "local-test-key"\n'
        'catalog = "anthropic"\n'
    )
    config = config_view(load_config(path, workspace=tmp_path))

    class Catalog:
        def context_window(self, provider, model, *, catalog_provider):
            assert (provider, model, catalog_provider) == (
                "vendor",
                "vendor-model",
                "anthropic",
            )
            return 128000

    provider = _create_provider(config, "vendor", catalog=Catalog())
    with provider.client(system_prompt="") as client:
        assert client.context_window == 128000


def test_provider_context_window_override_does_not_request_catalog(tmp_path):
    path = tmp_path / "clive.toml"
    path.write_text(
        "[providers.vendor]\n"
        'protocol = "openai-chat"\n'
        'endpoint = "https://example.test/chat/completions"\n'
        'model = "vendor-model"\n'
        'api_key = "local-test-key"\n'
        "[models.context_windows]\n"
        '"vendor/vendor-model" = 64000\n'
    )
    config = config_view(load_config(path, workspace=tmp_path))

    class Catalog:
        def context_window(self, *_args):
            pytest.fail("configured context window must avoid catalog lookup")

    provider = _create_provider(config, "vendor", catalog=Catalog())
    with provider.client(system_prompt="") as client:
        assert client.context_window == 64000


def test_anthropic_client_exposes_context_override_and_configured_output_cap(
    tmp_path,
):
    path = tmp_path / "clive.toml"
    path.write_text(
        '[anthropic]\nmodel = "claude-test"\nmax_tokens = 48000\n'
        "[models.context_windows]\n"
        '"anthropic/claude-test" = 128000\n'
    )
    config = config_view(load_config(path, workspace=tmp_path))

    class Catalog:
        def context_window(self, *_args):
            pytest.fail("configured context window must avoid catalog lookup")

    provider = _create_provider(config, "anthropic", catalog=Catalog())
    with provider.client(system_prompt="") as client:
        assert client.context_window == 128000
        assert client.output_token_limit == 48000


def test_provider_default_alias_uses_merged_target(tmp_path):
    path = tmp_path / "clive.toml"
    path.write_text(
        '[codex]\nmodel = "sol"\n[model_aliases]\nsol = "codex/user-sol"\n'
    )
    write_project_config(
        tmp_path, '[model_aliases]\nsol = "codex/project-sol"\n'
    )
    config = config_view(load_config(path, workspace=tmp_path))

    factory = _create_provider(config, "codex")
    with factory.client(system_prompt="") as client:
        assert client.model == "project-sol"


def test_provider_default_alias_rejects_another_provider(tmp_path):
    path = tmp_path / "clive.toml"
    path.write_text('[codex]\nmodel = "opus"\n')

    with pytest.raises(ValueError, match=r"codex\.model.*anthropic"):
        load_config(path, workspace=tmp_path)


@pytest.mark.parametrize(
    "definition",
    [
        'sol = ""',
        'sol = "gpt-6-sol"',
        'sol = "missing/gpt-6-sol"',
        '"bad/name" = "codex/gpt-6-sol"',
        "sol = 42",
    ],
)
def test_invalid_model_alias_fails_configuration_loading(tmp_path, definition):
    path = tmp_path / "clive.toml"
    path.write_text(f"[model_aliases]\n{definition}\n")

    with pytest.raises((TypeError, ValueError), match="model_aliases"):
        load_config(path, workspace=tmp_path)


def test_config_accepts_and_selects_a_general_provider(tmp_path):
    path = tmp_path / "clive.toml"
    path.write_text(
        'provider = "deepseek"\n'
        "[providers.deepseek]\n"
        'protocol = "openai-chat"\n'
        'endpoint = "https://api.deepseek.com/chat/completions"\n'
        'model = "deepseek-reasoner"\n'
        'api_key_env = ["DEEPSEEK_API_KEY"]\n'
    )

    conf = config_view(load_config(path, workspace=tmp_path))
    overridden = _select_model(conf, "deepseek/deepseek-chat")

    assert conf.providers.deepseek.protocol == "openai-chat"
    assert conf.providers.deepseek.max_tokens == 64_000
    assert overridden.provider == "deepseek"
    assert overridden.model == "deepseek-chat"
    client = _create_model_client(
        conf,
        provider="deepseek",
        model=None,
        prompt_cache_key=None,
        owner=None,
        recorder=None,
    )
    assert isinstance(client, LLMClient)
    assert client.provider == "deepseek"
    gate_client = _create_model_client(
        conf,
        provider="deepseek",
        system_prompt="",
        model=None,
        prompt_cache_key=None,
        owner=None,
        recorder=None,
    )
    assert isinstance(gate_client, LLMClient)
    assert gate_client is not client
    assert gate_client.provider == "deepseek"


def test_general_provider_accepts_inline_api_key(tmp_path):
    path = tmp_path / "clive.toml"
    path.write_text(
        '[providers.google]\nprotocol = "openai-chat"\n'
        'endpoint = "https://example.test/chat/completions"\n'
        'model = "gemini-test"\napi_key = "inline-secret"\n'
    )
    config = config_view(load_config(path, workspace=tmp_path))
    factory = _create_provider(config, "google")
    with factory.client(system_prompt="") as client:
        assert client.auth.valid_api_key() == "inline-secret"


def test_create_provider_wires_prompt_cache_key_to_general_provider(tmp_path):
    path = tmp_path / "clive.toml"
    path.write_text(
        '[providers.custom]\nprotocol = "openai-responses"\n'
        'endpoint = "https://example.test"\nmodel = "model"\n'
        'api_key = "inline-secret"\n'
    )
    config = config_view(load_config(path, workspace=tmp_path))
    factory = _create_provider(
        config, "custom", prompt_cache_key="wired-cache-key"
    )
    with factory.client(system_prompt="") as client:
        assert client._implementation._prompt_cache_key == "wired-cache-key"


@pytest.mark.parametrize("value", ['""', "123", "false", "[]"])
def test_general_provider_rejects_invalid_inline_api_key(tmp_path, value):
    path = tmp_path / "clive.toml"
    path.write_text(
        '[providers.custom]\nprotocol = "openai-chat"\n'
        'endpoint = "https://example.test"\nmodel = "model"\n'
        f"api_key = {value}\n"
    )
    with pytest.raises((TypeError, ValueError), match="api_key"):
        load_config(path, workspace=tmp_path)


def test_general_provider_rejects_unknown_protocol(tmp_path):
    path = tmp_path / "clive.toml"
    path.write_text(
        "[providers.custom]\n"
        'protocol = "magic"\nendpoint = "https://example.test"\n'
        'model = "model"\napi_key_env = ["CUSTOM_API_KEY"]\n'
    )

    with pytest.raises(ValueError, match="protocol is not supported"):
        load_config(path, workspace=tmp_path)


@pytest.mark.parametrize("provider", ["codex", "mistral", "anthropic"])
@pytest.mark.parametrize("model", [None, "", "override-model"])
def test_provider_model_override_preserves_default_and_empty_model(
    tmp_path, provider, model
):
    path = tmp_path / "clive.toml"
    path.write_text(
        '[anthropic]\nauthentication = "api_key"\n'
        '[providers.mistral]\nprotocol = "openai-chat"\n'
        'endpoint = "https://example.test/chat/completions"\n'
        'model = "default-model"\napi_key_env = ["CLIVE_TEST_API_KEY"]\n'
    )
    config = config_view(load_config(path, workspace=tmp_path))
    factory = _create_provider(config, provider)
    settings = (
        config.providers[provider]
        if provider == "mistral"
        else config[provider]
    )

    with factory.client(model=model, system_prompt="") as client:
        assert client.model == (settings.model if model is None else model)
    with factory.client(system_prompt="") as unmodified:
        assert unmodified.model == settings.model


@pytest.mark.parametrize("value", ["claude-test", "other/model", "/model"])
def test_command_line_model_rejects_invalid_value(tmp_path, value):
    config = config_view(load_config(None, workspace=tmp_path))

    with pytest.raises(ValueError):
        _select_model(config, value)


def test_providers_own_model_listing(tmp_path):
    path = tmp_path / "clive.toml"
    path.write_text(
        '[providers.mistral]\nprotocol = "openai-chat"\n'
        'endpoint = "https://example.test/chat/completions"\n'
        'model = "mistral-large-latest"\napi_key_env = ["CLIVE_TEST_API_KEY"]\n'
    )
    config = config_view(load_config(path, workspace=tmp_path))

    class Catalog:
        def __init__(self):
            self.calls = []

        def models(self, provider, fallback):
            self.calls.append((provider, fallback))
            return ("model-a", "model-b")

    catalog = Catalog()

    assert _create_provider(config, "codex", catalog=catalog).model_names() == (
        "model-a",
        "model-b",
    )
    assert _create_provider(
        config, "mistral", catalog=catalog
    ).model_names() == ("model-a", "model-b")
    assert catalog.calls == [
        ("codex", None),
        ("mistral", "mistral-large-latest"),
    ]


@pytest.mark.parametrize(
    "arguments",
    [
        ["models", "codex"],
        ["models", "codex", "--all"],
        ["--all", "models", "codex"],
    ],
)
def test_models_cli_default_filter_and_all(
    tmp_path, monkeypatch, capsys, arguments
):
    class Catalog:
        def __init__(self, _url, _timeout, *, provider_aliases, cancel):
            assert provider_aliases["codex"] == "openai"

        def models(self, provider, fallback):
            assert provider == "codex"
            assert fallback is None
            return (
                "gpt-4o",
                "gpt-4o-2024-08-06",
                "gpt-6-astra",
                "gpt-6.2-astra",
            )

    path = tmp_path / "clive.toml"
    path.write_text('session_root = "sessions"\n')
    monkeypatch.setattr("clive.app.ModelCatalog", Catalog)
    monkeypatch.setattr(
        sys, "argv", ["clive", "--config", str(path), *arguments]
    )
    main()
    lines = capsys.readouterr().out.splitlines()
    catalog, aliases = lines[: lines.index("")], lines[lines.index("") + 1 :]
    assert catalog == (
        [
            "codex/gpt-4o",
            "codex/gpt-4o-2024-08-06",
            "codex/gpt-6-astra",
            "codex/gpt-6.2-astra",
        ]
        if "--all" in arguments
        else ["codex/gpt-6.2-astra"]
    )
    assert "sol -> codex/gpt-6.2-sol" in aliases
    assert "astra -> codex/gpt-6.3-astra" in aliases
    assert not any("anthropic/" in line for line in aliases)
    assert not (tmp_path / "sessions").exists()


@pytest.mark.parametrize("arguments", [["--all"], ["tail", "file", "--all"]])
def test_all_flag_is_only_accepted_for_models(monkeypatch, capsys, arguments):
    monkeypatch.setattr(sys, "argv", ["clive", *arguments])
    with pytest.raises(SystemExit) as caught:
        main()
    assert caught.value.code == 2
    assert "--all can only be used with models" in capsys.readouterr().err


def test_project_config_overrides_user_and_packaged_defaults(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    user_path = tmp_path / "user" / "clive.toml"
    user_path.parent.mkdir()
    user_path.write_text(
        '[codex]\nmodel = "user-model"\n[tools]\nmax_rounds = 12\n'
    )
    workspace = tmp_path / "project"
    project_path = write_project_config(
        workspace,
        '[codex]\nmodel = "project-model"\n[tools]\nenabled = false\n',
    )

    conf = config_view(load_config(user_path, workspace=workspace))

    assert conf.codex.model == "project-model"
    assert conf.tools.max_rounds == 12
    assert not conf.tools.enabled
    assert conf.anthropic.oauth.token_url.startswith("https://")
    assert [Path(item["path"]).name for item in conf.startup_files] == [
        "default.toml",
        "clive.toml",
        ".clive.toml",
        "system_prompt.md",
    ]
    notice = rendering.startup_files_display_message(conf.startup_files)
    assert (
        f"Reading {project_path} (31 tok) (project configuration overrides)"
        in notice
    )


def test_mcp_definitions_merge_by_name_across_config_layers(tmp_path):
    token_file = tmp_path / "token.json"
    user_path = tmp_path / "user.toml"
    user_path.write_text(
        "[mcps.files]\n"
        'type = "local"\n'
        'command = ["mcp-files", "--stdio"]\n'
        "enabled = true\n"
        "timeout_seconds = 30\n"
    )
    write_project_config(
        tmp_path,
        "[mcps.files]\nenabled = false\n"
        "[mcps.docs]\n"
        'type = "remote"\n'
        'url = "https://example.test/mcp"\n'
        'headers = { Authorization = "Bearer token" }\n'
        f'bearer_token_file = "{token_file}"\n'
        'bearer_token_json_path = ["service", "key"]\n'
        'user_agent = "custom-client/1"\n'
        "enabled = true\n"
        "timeout_seconds = 20\n",
    )

    conf = config_view(load_config(user_path, workspace=tmp_path))

    assert not conf.mcps.files.enabled
    assert conf.mcps.files.command == ["mcp-files", "--stdio"]
    assert conf.mcps.docs.type == "remote"
    assert conf.mcps.docs.headers["Authorization"] == "Bearer token"
    assert conf.mcps.docs.bearer_token_file == str(token_file)
    assert conf.mcps.docs.bearer_token_json_path == ["service", "key"]
    assert conf.mcps.docs.user_agent == "custom-client/1"


def test_project_relative_paths_resolve_from_project_config(tmp_path):
    project_path = write_project_config(
        tmp_path,
        'session_root = "sessions"\nsystem_prompt_file = "prompt.md"\n',
    )
    (project_path.parent / "prompt.md").write_text("Project prompt.\n")

    conf = config_view(load_config(None, workspace=tmp_path))

    assert conf.session_root == project_path.parent / "sessions"
    assert conf.system_prompt == "Project prompt.\n"


def test_config_accepts_named_secondary_ais(tmp_path):
    path = tmp_path / "clive.toml"
    path.write_text(
        '[ai]\nprimary_name = "lead"\n'
        "[[ai.secondary]]\n"
        'name = "reviewer"\nprovider = "anthropic"\n'
        'model = "claude-sonnet-4-6"\n'
    )

    conf = config_view(load_config(path))

    assert conf.ai.primary_name == "lead"
    assert conf.ai.secondary == [
        {
            "name": "reviewer",
            "provider": "anthropic",
            "model": "claude-sonnet-4-6",
        }
    ]


def test_config_rejects_duplicate_ai_names(tmp_path):
    path = tmp_path / "clive.toml"
    path.write_text(
        '[ai]\nprimary_name = "reviewer"\n'
        "[[ai.secondary]]\n"
        'name = "reviewer"\nprovider = "codex"\nmodel = "model"\n'
    )

    with pytest.raises(ValueError, match="duplicate AI name: reviewer"):
        load_config(path)


def test_relative_system_prompt_and_startup_sources_are_tracked(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    (tmp_path / "prompt.md").write_text("Custom prompt.\n")
    (tmp_path / "AGENTS.md").write_text("Use the smallest change.\n")
    (tmp_path / "treatise.md").write_text("Optimize reader time.\n")
    path = tmp_path / "clive.toml"
    path.write_text(
        'system_prompt_file = "prompt.md"\n'
        'instruction_files = ["treatise.md"]\n'
    )

    config = load_config(path, workspace=tmp_path)
    conf = config_view(config)

    assert conf.system_prompt == "Custom prompt.\n"
    assert [Path(item["path"]).name for item in conf.startup_files] == [
        "default.toml",
        "clive.toml",
        "prompt.md",
        "AGENTS.md",
        "treatise.md",
    ]
    assert [item["instructions"] for item in conf.startup_files] == [
        False,
        False,
        True,
        False,
        False,
    ]
    instructions = [item for item in conf.startup_files if item["instructions"]]
    assert [item["digest"] for item in instructions] == [
        content_digest(b"Custom prompt.\n")
    ]
    assert conf.startup_files[-2]["model_report_instructions"] == (
        "Use the smallest change.\n"
    )
    assert conf.startup_files[-1]["model_report_instructions"] == (
        "Optimize reader time.\n"
    )


def test_instruction_digest_changes_with_the_file(tmp_path):
    """A path alone stops describing what was sent once the file moves on."""
    prompt_path = tmp_path / "prompt.md"
    prompt_path.write_text("First prompt.\n")
    path = tmp_path / "clive.toml"
    path.write_text('system_prompt_file = "prompt.md"\n')
    before_config = load_config(path, workspace=tmp_path)
    before = next(
        item
        for item in config_view(before_config).startup_files
        if item["instructions"]
    )

    prompt_path.write_text("Second prompt.\n")
    after = next(
        item
        for item in config_view(
            load_config(path, workspace=tmp_path)
        ).startup_files
        if item["instructions"]
    )

    assert before["path"] == after["path"]
    assert before["digest"] != after["digest"]


def test_instruction_files_require_non_empty_paths(tmp_path):
    path = tmp_path / "clive.toml"
    path.write_text('instruction_files = [""]\n')

    with pytest.raises(TypeError, match=r"instruction_files\[0\]"):
        load_config(path, workspace=tmp_path)


def test_claude_instructions_are_fallback_only(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    (tmp_path / "AGENTS.md").write_text("")
    (tmp_path / "CLAUDE.md").write_text("must not load\n")

    config = load_config(None, workspace=tmp_path)
    conf = config_view(config)
    repository = next(
        item
        for item in conf.startup_files
        if Path(item["path"]).name == "AGENTS.md"
    )

    assert repository["model_report_instructions"] == ""
    assert "must not load" not in conf.system_prompt


def test_session_directory_has_unambiguous_identifier(tmp_path):
    directory = create_session_directory(tmp_path)

    assert re.fullmatch(
        r"\d{8}T\d{4}Z_[abcdefghjkmnprstuvwxyz]{8}_session", directory.name
    )


def test_short_code_finds_one_existing_session(tmp_path):
    first = tmp_path / "20260818T0100Z_ABCDEFGH_session"
    second = tmp_path / "20260818T0200Z_ZYXWVUTS_session"
    first.mkdir()
    second.mkdir()

    assert _find_session_directory(tmp_path, "abc") == first


def test_uppercase_resume_code_finds_lowercase_session(tmp_path):
    session = tmp_path / "20260818T0100Z_abcdefgh_session"
    session.mkdir()

    assert _find_session_directory(tmp_path, "ABC") == session


def test_ambiguous_resume_code_is_rejected(tmp_path):
    (tmp_path / "20260818T0100Z_ABCDEFGH_session").mkdir()
    (tmp_path / "20260818T0200Z_ABCPRSTU_session").mkdir()

    with pytest.raises(ValueError, match="ambiguous"):
        _find_session_directory(tmp_path, "abc")


def test_resume_command_preserves_arguments_and_replaces_old_code():
    arguments = [
        "/opt/clive bin/clive",
        "--config",
        "/home/user/my config.toml",
        "--resume=OLD",
        "--install-tools",
    ]

    assert _resume_command(arguments, "ABCDEFGH") == (
        "'/opt/clive bin/clive' --config '/home/user/my config.toml' "
        "--install-tools -r ABCDEFGH"
    )


def test_new_session_arguments_drop_resume_option():
    arguments = ["clive", "--config", "clive.toml", "-r", "OLD", "-q"]

    assert _without_resume(arguments) == [
        "clive",
        "--config",
        "clive.toml",
        "-q",
    ]


def test_active_session_resume_is_rejected_without_copying(tmp_path):
    source = tmp_path / "20260818T0100Z_ABCDEFGH_session"
    source.mkdir()
    (source / "prefix.log").write_text("<response>history</response>\n")

    with SessionLease.acquire(source):
        with pytest.raises(SessionInUseError, match="already active"):
            _resume_session_lease(source, None)

    assert list(tmp_path.iterdir()) == [source]


def test_inactive_session_resume_locks_original_without_copy(tmp_path):
    source = tmp_path / "20260818T0100Z_ABCDEFGH_session"
    source.mkdir()

    with _resume_session_lease(source, None):
        assert (source / ".session.lock").is_file()


def test_session_startup_log_failure_releases_lease(tmp_path, monkeypatch):
    config = tmp_path / "clive.toml"
    config.write_text('session_root = "sessions"\n')
    session = tmp_path / "sessions" / "20260818T0100Z_abcdefgh_session"
    log_path = session / PYTHON_LOG_FILENAME
    log_path.mkdir(parents=True)
    monkeypatch.setattr(
        sys, "argv", ["clive", "--config", str(config), "--resume", "abc"]
    )

    # Hold on to the traceback so collection cannot release the lock for us.
    with pytest.raises(IsADirectoryError) as failure:
        main()

    assert failure.value.filename == str(log_path)
    with SessionLease.acquire(session):
        assert SessionLease.try_acquire(session) is None


@pytest.mark.parametrize(
    ("blocked_file", "journals"),
    [
        ("ais.json", {"conversation.reviewer.jsonl"}),
        ("shell.log", {"conversation.jsonl", "conversation.reviewer.jsonl"}),
    ],
)
def test_partial_startup_closes_open_journals(
    tmp_path, monkeypatch, request, blocked_file, journals
):
    config = tmp_path / "clive.toml"
    config.write_text(PARTIAL_STARTUP_CONFIG)
    session = tmp_path / "sessions" / "20260818T0100Z_abcdefgh_session"
    blocked_path = session / blocked_file
    blocked_path.mkdir(parents=True)
    monkeypatch.setattr(
        sys, "argv", ["clive", "--config", str(config), "--resume", "abc"]
    )
    stores = {}

    def open_store(path):
        store = HistoryStore(path)
        request.addfinalizer(store.close)
        stores[path.name] = store
        return store

    monkeypatch.setattr("clive.app.HistoryStore", open_store)

    with pytest.raises(IsADirectoryError) as failure:
        main()

    assert failure.value.filename == str(blocked_path)
    assert stores.keys() == journals
    assert all(store._log.closed for store in stores.values())


def test_main_uses_configured_session_root_and_tracks_startup(
    interactive_cli, tmp_path, capsys
):
    path = interactive_cli()

    main()

    directory = next((tmp_path / "sessions").iterdir())
    assert "Startup files read:" in (directory / "prefix.log").read_text()
    output = capsys.readouterr().out
    assert "CLIVE / 0.1.0" in output
    assert "Reading" in output
    assert "default.toml" in output
    assert "clive.toml" in output
    assert "(default configuration)" in output
    assert f"Reading {path} (11 tok) (user configuration overrides)" in output
    assert "(system prompt)" in output
    assert "programming_treatise.md" not in output
    assert (
        "# A Treatise on Literate Object-Oriented Programming"
        not in (directory / "prefix.log").read_text()
    )
    assert "Startup files read:" not in output
    assert "Tools offered:" not in output


def test_main_quiet_suppresses_startup_output(interactive_cli, capsys):
    interactive_cli("-q")

    main()

    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    ("model", "requested", "effective"),
    [
        ("codex/gpt-6-luna", "max", "max"),
        ("xai/grok-4.7", "max", "xhigh"),
        ("xai/grok-4.7", "none", "minimal"),
    ],
)
def test_startup_effort_uses_closest_model_level(
    interactive_cli, capsys, model, requested, effective
):
    interactive_cli(
        "--model", model, "--effort", requested, input_text="/effort\n/exit\n"
    )

    main()

    assert f"Effort: {effective}" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("model", "accepted", "rejected"),
    [
        ("codex/gpt-6-luna", "max", "minimal"),
        ("xai/grok-4.7", "minimal", "max"),
    ],
)
def test_interactive_effort_accepts_only_native_levels(
    interactive_cli, capsys, model, accepted, rejected
):
    interactive_cli(
        "--model",
        model,
        input_text=f"/effort {accepted}\n/effort {rejected}\n/effort\n/exit\n",
    )

    main()

    output = capsys.readouterr().out
    assert output.count(f"Effort: {accepted}") == 2
    assert f"Effort: {rejected}" not in output


def test_interactive_effort_uses_new_models_native_levels(
    interactive_cli, capsys
):
    interactive_cli(
        "--model",
        "codex/gpt-6-luna",
        input_text=(
            "/effort none\n/effort low\n/model codex/gpt-6-astra\n"
            "/effort none\n/effort\n/exit\n"
        ),
    )

    main()

    output = capsys.readouterr().out
    assert "Model: codex/gpt-6-astra" in output
    assert output.count("Effort: none") == 1
    assert output.count("Effort: low") == 2


def test_model_switch_clears_unsupported_effort_and_notifies_user(
    interactive_cli, capsys
):
    interactive_cli(
        "--model",
        "codex/gpt-6-luna",
        input_text="/effort none\n/model codex/gpt-6-astra\n/effort\n/exit\n",
    )

    main()

    output = capsys.readouterr().out
    assert "Effort: none" in output
    assert "Model: codex/gpt-6-astra" in output
    assert "cleared" in output.lower()
    assert "Effort: unavailable" in output


def test_interactive_sonnet55_rejects_none_and_accepts_high(
    interactive_cli, capsys
):
    interactive_cli(
        "--model",
        "anthropic/claude-sonnet-5-5",
        input_text="/effort high\n/effort none\n/effort\n/exit\n",
    )

    main()

    output = capsys.readouterr().out
    assert output.count("Effort: high") == 2
    assert "Effort: none" not in output


def test_interactive_legacy_anthropic_has_no_native_effort_control(
    interactive_cli, capsys
):
    interactive_cli(
        "--model",
        "anthropic/claude-opus-4-5-20251101",
        input_text="/effort high\n/effort\n/exit\n",
    )

    main()

    output = capsys.readouterr().out
    assert "effort options unavailable" in output
    assert "Effort: unavailable" in output


def test_main_skills_lists_discovered_skill_with_tools_disabled(
    tmp_path, monkeypatch, capsys
):
    path = tmp_path / "clive.toml"
    path.write_text('session_root = "sessions"\n[tools]\nenabled = false\n')
    skill = tmp_path / ".agents/skills/selected/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text(
        "---\nname: selected\ndescription: Selected task guidance\n---\nBody\n"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["clive", "-q", "--config", str(path)])
    monkeypatch.setattr(sys, "stdin", io.StringIO("/skills -v\n/exit\n"))

    main()

    output = capsys.readouterr().out
    assert "Selected task guidance" in output
    assert str(skill) in output


def test_main_accepts_one_shot_prompt(tmp_path, monkeypatch):
    path = tmp_path / "clive.toml"
    path.write_text('session_root = "sessions"\n')
    received = []

    def run(arguments, *_args, **_kwargs):
        received.append(arguments.prompt)
        return tmp_path

    monkeypatch.setattr("clive.app._run_configured", run)
    monkeypatch.setattr(
        sys, "argv", ["clive", "--config", str(path), "-p", "instructions"]
    )

    main()

    assert received == ["instructions"]


@pytest.mark.parametrize("repaint", [False, True])
def test_restart_process_preserves_session_and_repaint(
    tmp_path, monkeypatch, repaint
):
    executed = {}

    def exec_process(file, arguments, environment):
        executed.update({
            "file": file,
            "arguments": arguments,
            "environment": environment,
        })

    monkeypatch.setattr(os, "execvpe", exec_process)
    monkeypatch.setattr(sys, "argv", ["clive", "--quiet"])

    monkeypatch.setenv("_CLIVE_RESTART_REPAINT", "1")
    with SessionLease.acquire(tmp_path) as lease:
        descriptor = lease.fileno()
        _restart_process(
            tmp_path,
            "codex",
            InputHistory(("saved",)),
            repaint=repaint,
            lock_descriptor=descriptor,
        )
        assert os.get_inheritable(descriptor)
        assert executed["environment"]["_CLIVE_SESSION_LOCK_FD"] == str(
            descriptor
        )
    assert executed["environment"]["_CLIVE_RESTART_SESSION"] == str(tmp_path)
    restored = InputHistory()
    assert restore_restart_history(tmp_path, restored) == "codex"
    assert restored.values() == ("saved",)

    assert executed["file"] == "clive"
    assert executed["arguments"] == ["clive", "--quiet"]
    assert executed["environment"]["_CLIVE_RESTARTED"] == "1"
    assert (
        executed["environment"].get("_CLIVE_RESTART_REPAINT") == "1"
    ) is repaint


@pytest.mark.parametrize(
    ("environment", "arguments", "redraw"),
    [
        ({}, [], False),
        ({"_CLIVE_RESTARTED": "1"}, [], False),
        ({"_CLIVE_RESTARTED": "1", "_CLIVE_RESTART_REPAINT": "1"}, [], True),
        ({}, ["--resume", "ABCDEFGH"], True),
    ],
)
def test_main_distinguishes_restoration_from_repaint(
    tmp_path, monkeypatch, environment, arguments, redraw
):
    path = tmp_path / "clive.toml"
    path.write_text('session_root = "sessions"\n')
    received = []

    def run(_arguments, _config, restoring, redraw_journal, *_args, **_kwargs):
        received.append((restoring, redraw_journal))
        return tmp_path

    for name in ("_CLIVE_RESTARTED", "_CLIVE_RESTART_REPAINT"):
        monkeypatch.delenv(name, raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("clive.app._run_configured", run)
    monkeypatch.setattr(
        "clive.app._find_session_directory", lambda *_: tmp_path
    )
    monkeypatch.setattr(
        sys, "argv", ["clive", "--config", str(path), *arguments]
    )

    main()

    assert received == [(bool(environment) or bool(arguments), redraw)]


def test_install_tools_omits_go(tmp_path, monkeypatch):
    class Mode:
        def __init__(self):
            self.installed = False

        def pre_install(self):
            self.installed = True

        def install(self):
            self.installed = True

    class McpClient:
        def __init__(self, _config, _shutdown, *, owner, **_keywords):
            owner.add(self)

        def wait_for_catalogs(self, _timeout):
            return []

        def close(self):
            pass

    python_mode = Mode()
    typescript_mode = Mode()
    rust_mode = Mode()
    jaq_environment = Mode()
    ripgrep_environment = Mode()

    def unexpected_go(*_args, **_kwargs):
        pytest.fail("install-tools must not construct Go mode")

    monkeypatch.setattr("clive.app.GoMode", unexpected_go)
    monkeypatch.setattr(
        "clive.app._create_jaq_environment", lambda _config: jaq_environment
    )
    monkeypatch.setattr(
        "clive.app._create_ripgrep_environment",
        lambda _config: ripgrep_environment,
    )
    monkeypatch.setattr("clive.app.PythonMode", lambda *_a, **_k: python_mode)
    monkeypatch.setattr(
        "clive.app.TypeScriptMode", lambda *_a, **_k: typescript_mode
    )
    monkeypatch.setattr("clive.app.RustMode", lambda *_a, **_k: rust_mode)
    monkeypatch.setattr("clive.app._create_mcp_service", McpClient)

    path = tmp_path / "clive.toml"
    path.write_text("")
    config = config_view(load_config(path, workspace=tmp_path))
    _install_tools(config, Shutdown())

    assert python_mode.installed
    assert typescript_mode.installed
    assert rust_mode.installed
    assert jaq_environment.installed
    assert ripgrep_environment.installed


def test_main_install_tools_loads_config_and_exits(tmp_path, monkeypatch):
    path = tmp_path / "clive.toml"
    path.write_text("")
    received = []
    monkeypatch.setattr(
        "clive.app._install_tools",
        lambda config, _shutdown: received.append(config),
    )
    monkeypatch.setattr(
        sys, "argv", ["clive", "--config", str(path), "--install-tools"]
    )

    main()

    assert len(received) == 1


@pytest.mark.parametrize("json_output", [False, True])
def test_main_quotas_loads_config_prints_report_and_exits(
    tmp_path, monkeypatch, capsys, json_output
):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    path = tmp_path / "clive.toml"
    path.write_text("")
    checked = []

    class Checker:
        def __init__(self, settings, *, oauth_beta):
            assert settings.timeout_seconds == 10

        def check(self, targets):
            checked.extend(targets)
            return ()

    monkeypatch.setattr("clive.app.QuotaChecker", Checker)
    monkeypatch.setattr(
        "clive.app._configured_quota_targets",
        lambda _config: (("provider", "auth", "config"),),
    )
    monkeypatch.setattr(
        "clive.app.format_quotas",
        lambda _results, *, color, now, projections, columns: (
            "quota report" if not color else "colored"
        ),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["clive", "--config", str(path), "--quota"]
        + (["--json"] if json_output else []),
    )

    main()

    assert checked == [("provider", "auth", "config")]
    assert capsys.readouterr().out == (
        "[]\n" if json_output else "quota report\n"
    )


@pytest.mark.parametrize("option", ["--quota", "--quotas"])
def test_main_quotas_json_preserves_all_result_fields(
    tmp_path, monkeypatch, capsys, option
):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    path = tmp_path / "clive.toml"
    path.write_text("")
    credits = ResetCredits({
        "available_count": 3,
        "applicable_available_count": 2,
    })
    credits.load({
        "credits": [
            {
                "title": "Extra reset",
                "status": "available",
                "expires_at": "2026-12-01T00:00:00Z",
                "is_supported_by_plan": False,
            }
        ]
    })
    credits.detail = "grant lookup incomplete"
    credits.notice = "limited eligibility"

    class Checker:
        def __init__(self, settings, *, oauth_beta):
            pass

        def check(self, _targets):
            return (
                QuotaResult(
                    "codex",
                    "ok",
                    plan="pro",
                    windows=(
                        QuotaObservation(
                            "session", "5h", 18000, 12.5, "2026-12-01T00:00:00Z"
                        ),
                    ),
                    balances=(("USD", "10.25"),),
                    reset_credits=credits,
                ),
                QuotaResult("other", "failed", detail="HTTP 503"),
                QuotaResult("unsupported", "unavailable"),
            )

    monkeypatch.setattr("clive.app.QuotaChecker", Checker)
    monkeypatch.setattr(
        "clive.app._configured_quota_targets", lambda _config: ()
    )
    monkeypatch.setattr(
        sys, "argv", ["clive", "--config", str(path), option, "--json"]
    )

    main()

    captured = capsys.readouterr()
    assert json.loads(captured.out) == [
        {
            "provider": "codex",
            "status": "ok",
            "plan": "pro",
            "windows": [
                {
                    "label": "5h",
                    "used_percent": 12.5,
                    "reset_at": "2026-12-01T00:00:00Z",
                }
            ],
            "balances": [{"currency": "USD", "total": "10.25"}],
            "detail": None,
            "reset_credits": {
                "available": 3,
                "applicable": 2,
                "entries": [
                    {
                        "title": "Extra reset",
                        "status": "available",
                        "expires_at": "2026-12-01T00:00:00+00:00",
                        "supported_by_plan": False,
                    }
                ],
                "detail": "grant lookup incomplete",
                "notice": "limited eligibility",
            },
        },
        {
            "provider": "other",
            "status": "failed",
            "plan": None,
            "windows": [],
            "balances": [],
            "detail": "HTTP 503",
            "reset_credits": None,
        },
        {
            "provider": "unsupported",
            "status": "unavailable",
            "plan": None,
            "windows": [],
            "balances": [],
            "detail": None,
            "reset_credits": None,
        },
    ]
    assert captured.err == ""
    snapshots = tmp_path / "clive" / "quota-snapshots.json"
    records = json.loads(snapshots.read_text())["series"]["codex"]["session"]
    assert records[-1]["used"] == 12.5


@pytest.mark.parametrize("options", [[], ["models"], ["-p", "hello"]])
def test_main_json_without_quotas_rejects_arguments(
    monkeypatch, capsys, options
):
    monkeypatch.setattr(sys, "argv", ["clive", "--json", *options])

    with pytest.raises(SystemExit) as error:
        main()

    assert error.value.code == 2
    assert "--json requires --quota" in capsys.readouterr().err


def test_main_quotas_uses_saved_snapshot_on_next_invocation(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    config = tmp_path / "clive.toml"
    config.write_text("")
    results = iter((
        QuotaResult(
            "codex",
            "ok",
            windows=(
                QuotaObservation(
                    "session", "5h", 18000, 10, "2026-01-01T14:00:00Z"
                ),
            ),
        ),
        QuotaResult(
            "codex",
            "ok",
            windows=(
                QuotaObservation(
                    "session", "5h", 18000, 35, "2026-01-01T14:00:00Z"
                ),
            ),
        ),
    ))

    class Checker:
        def __init__(self, settings, *, oauth_beta):
            assert settings.timeout_seconds == 10

        def check(self, targets):
            return (next(results),)

    instants = iter((
        datetime(2026, 1, 1, 12, tzinfo=UTC),
        datetime(2026, 1, 1, 12, 30, tzinfo=UTC),
    ))

    class Clock:
        @staticmethod
        def now(_tz):
            return next(instants)

    monkeypatch.setattr("clive.app.QuotaChecker", Checker)
    monkeypatch.setattr("clive.app.datetime", Clock)
    monkeypatch.setattr(
        "clive.app._configured_quota_targets", lambda _config: ()
    )
    monkeypatch.setattr(
        sys, "argv", ["clive", "--config", str(config), "--quotas"]
    )

    main()
    first = capsys.readouterr().out
    main()
    second = capsys.readouterr().out

    assert "10%" in first
    assert "resets in 2h 0m" in first
    assert "35%" in second
    assert "resets in 1h 30m" in second
    path = tmp_path / "clive" / "quota-snapshots.json"
    records = json.loads(path.read_text())["series"]["codex"]["session"]
    assert records[-1]["used"] == 35


def test_main_creates_ai_registry_and_secondary_conversation(
    tmp_path, monkeypatch
):
    path = tmp_path / "clive.toml"
    path.write_text(
        'session_root = "sessions"\n'
        "[ai]\n"
        "[[ai.secondary]]\n"
        'name = "reviewer"\nprovider = "codex"\n'
        'model = "review-model"\n'
    )
    monkeypatch.setattr(sys, "argv", ["clive", "--config", str(path)])
    monkeypatch.setattr(sys, "stdin", io.StringIO("/exit\n"))

    main()

    directory = next((tmp_path / "sessions").iterdir())
    registry = json.loads((directory / "ais.json").read_text())
    assert [item["name"] for item in registry] == ["primary", "reviewer"]
    assert registry[1]["model"] == "review-model"
    assert (directory / "conversation.reviewer.jsonl").is_file()
    terminal_state_path = directory / "terminal-state.jsonl"
    terminal_states = [
        json.loads(line)
        for line in terminal_state_path.read_text().splitlines()
    ]
    assert [record["event"] for record in terminal_states] == [
        "startup",
        "exit",
    ]


def test_main_resumes_existing_session_by_short_code(interactive_cli, tmp_path):
    interactive_cli()
    main()
    directory = next((tmp_path / "sessions").iterdir())
    code = directory.name.split("_")[1]

    interactive_cli("-r", code[:3])
    main()

    assert list((tmp_path / "sessions").iterdir()) == [directory]


@pytest.mark.parametrize("flag", ["-v", "--verbose"])
def test_main_accepts_verbose_flag(tmp_path, monkeypatch, flag):
    path = tmp_path / "clive.toml"
    path.write_text('session_root = "sessions"\n')
    received = []

    def run(arguments, *_args, **_kwargs):
        received.append(arguments.verbose)
        return tmp_path

    monkeypatch.setattr("clive.app._run_configured", run)
    monkeypatch.setattr(
        sys, "argv", ["clive", "--config", str(path), "-p", "ask", flag]
    )

    main()

    assert received == [True]


def test_main_enables_anthropic_provider_tools(tmp_path, monkeypatch, capsys):
    path = tmp_path / "clive.toml"
    path.write_text(
        'session_root = "sessions"\nprovider = "anthropic"\n'
        '[anthropic]\nauthentication = "subscription"\n'
    )
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(sys, "argv", ["clive", "--config", str(path)])
    monkeypatch.setattr(sys, "stdin", io.StringIO("/exit\n"))

    main()

    assert "tools disabled" not in capsys.readouterr().out


def test_main_colorizes_terminal_output(interactive_cli, monkeypatch):
    interactive_cli()
    output = TerminalOutput()
    monkeypatch.delenv("NO_COLOR", raising=False)

    with redirect_stdout(output):
        main()

    assert "\x1b[1;38;2;86;182;194mCLIVE\x1b[0m" in output.getvalue()


def test_tail_replays_a_fragment_that_spans_lines_once(
    tmp_path, monkeypatch, capsys
):
    """Splitting a transcript on newlines cuts elements in half."""
    transcript = tmp_path / "prefix.log"
    transcript.write_text(
        rendering.mark_local_presentation("<clive>first\nsecond</clive>\n")
    )

    def stop_tailing(_seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(rendering.time, "sleep", stop_tailing)
    monkeypatch.setattr(sys, "argv", ["clive", "tail", str(transcript)])

    main()

    output = re.sub(r"\x1b\[[0-9;]*m", "", capsys.readouterr().out)
    assert output.count("second") == 1
    assert "</clive>" not in output


def test_tail_replays_command_output_beside_the_transcript(
    tmp_path, monkeypatch, capsys
):
    transcript = tmp_path / "prefix.log"
    write_output(
        tmp_path / "AAAAAAAA_output.log",
        b"\x1b[31mred\x1b[0m\n",
        kind="terminal",
    )
    transcript.write_text(
        '<command-output path="AAAAAAAA_output.log" '
        'max-bytes="12" bytes="12"/>\n'
    )

    def stop_tailing(_seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(rendering.time, "sleep", stop_tailing)
    monkeypatch.setattr(sys, "argv", ["clive", "tail", str(transcript)])

    main()

    assert "\x1b[31mred\x1b[0m\n" in capsys.readouterr().out


def test_tail_uses_explicit_filename(tmp_path, monkeypatch):
    missing = tmp_path / "missing.log"
    monkeypatch.setattr(sys, "argv", ["clive", "tail", str(missing)])

    with pytest.raises(FileNotFoundError):
        main()


@pytest.mark.parametrize(
    ("setting", "value", "error"),
    [
        ("lookback_seconds", "[]", ValueError),
        ("lookback_seconds", "[0]", ValueError),
        ("lookback_seconds", "[-1]", ValueError),
        ("lookback_seconds", "[true]", TypeError),
        ("lookback_seconds", "[1.5]", TypeError),
        ("history_max_samples", "1", ValueError),
        ("history_max_samples", "true", TypeError),
    ],
)
def test_config_rejects_invalid_quota_trend_settings(
    tmp_path, setting, value, error
):
    path = tmp_path / "clive.toml"
    path.write_text(f"[quotas]\n{setting} = {value}\n")
    with pytest.raises(error, match=rf"quotas\.{setting}"):
        load_config(path)


def test_config_accepts_quota_trend_overrides(tmp_path):
    path = tmp_path / "clive.toml"
    path.write_text(
        "[quotas]\nlookback_seconds = [600, 7200]\nhistory_max_samples = 2\n"
    )
    conf = config_view(load_config(path))
    assert conf.quotas.lookback_seconds == [600, 7200]
    assert conf.quotas.history_max_samples == 2


def test_compaction_reserve_defaults_and_zero_overrides_are_valid(tmp_path):
    path = tmp_path / "clive.toml"
    path.write_text("")
    defaults = config_view(load_config(path, workspace=tmp_path))

    assert defaults.compaction.output_reserve_tokens == 16384
    assert defaults.compaction.input_reserve_tokens == 16384

    path.write_text(
        "[compaction]\noutput_reserve_tokens = 0\ninput_reserve_tokens = 0\n"
    )

    config = config_view(load_config(path, workspace=tmp_path))

    assert config.compaction.output_reserve_tokens == 0
    assert config.compaction.input_reserve_tokens == 0


@pytest.mark.parametrize(
    ("setting", "value", "error", "message"),
    [
        ("output_reserve_tokens", "-1", ValueError, "must be non-negative"),
        ("input_reserve_tokens", "true", TypeError, "must be int"),
    ],
)
def test_compaction_reserves_reject_negative_or_non_integer_values(
    tmp_path, setting, value, error, message
):
    path = tmp_path / "clive.toml"
    path.write_text(f"[compaction]\n{setting} = {value}\n")

    with pytest.raises(error, match=message):
        load_config(path, workspace=tmp_path)


def test_user_config_selects_anthropic_provider(tmp_path):
    path = tmp_path / "clive.toml"
    path.write_text(
        'provider = "anthropic"\n'
        '[anthropic]\nmodel = "claude-opus"\nmax_tokens = 32000\n'
    )
    config = load_config(path)
    conf = config_view(config)
    assert conf.provider == "anthropic"
    assert conf.anthropic.model == "claude-opus"
    assert conf.anthropic.max_tokens == 32_000


@pytest.mark.parametrize(
    ("section", "setting", "value", "message"),
    [
        ("quotas", "timeout_seconds", 0, r"quotas\.timeout_seconds"),
        (
            "compaction",
            "target_tokens",
            0,
            r"compaction\.target_tokens must be positive",
        ),
        (
            "compaction",
            "trigger_tokens",
            0,
            r"compaction\.trigger_tokens must be positive",
        ),
        ("tools", "max_rounds", -1, r"tools\.max_rounds"),
        (
            "subagents",
            "max_tool_rounds",
            -1,
            r"subagents\.max_tool_rounds must be non-negative",
        ),
        (
            "tools",
            "install_timeout_seconds",
            0,
            r"tools\.install_timeout_seconds",
        ),
    ],
    ids=[
        "quota-timeout",
        "compaction-target",
        "compaction-trigger",
        "tool-round-limit",
        "subagent-round-limit",
        "tool-install-timeout",
    ],
)
def test_config_rejects_out_of_range_limits(
    tmp_path, section, setting, value, message
):
    path = tmp_path / "clive.toml"
    path.write_text(f"[{section}]\n{setting} = {value}\n")

    with pytest.raises(ValueError, match=message):
        load_config(path)


@pytest.mark.parametrize(
    ("table", "message"),
    [
        (
            '[providers.p]\nprotocol = "chat"\n',
            r"^providers\.p is missing: endpoint, model$",
        ),
        (
            (
                '[providers.p]\nprotocol = "chat"\nendpoint = "https://e"\n'
                'model = "m"\napi_key = "k"\nzeta = 1\nalpha = 2\n'
            ),
            r"^unknown configuration key: providers\.p\.alpha$",
        ),
        (
            '[mcps.s]\ntype = "local"\nenabled = true\n',
            r"^mcps\.s is missing: command, timeout_seconds$",
        ),
        (
            (
                '[mcps.s]\ntype = "remote"\nenabled = true\n'
                'timeout_seconds = 5\nurl = "https://e"\ncommand = ["x"]\n'
            ),
            r"^unknown configuration key: mcps\.s\.command$",
        ),
    ],
    ids=["provider-missing", "provider-unknown", "mcp-missing", "mcp-unknown"],
)
def test_config_reports_missing_and_unknown_dynamic_keys(
    tmp_path, table, message
):
    path = tmp_path / "clive.toml"
    path.write_text(table)

    with pytest.raises(ValueError, match=message):
        load_config(path)


def test_absolute_session_root_remains_absolute(tmp_path):
    session_root = tmp_path / "sessions"
    path = tmp_path / "clive.toml"
    path.write_text(f'session_root = "{session_root}"\n')
    assert config_view(load_config(path)).session_root == session_root


def test_config_reloads_by_swapping_complete_views(tmp_path):
    path = tmp_path / "clive.toml"
    path.write_text("[tools]\nmax_rounds = 10\n")
    config = load_config(path, workspace=tmp_path)

    with config as before:
        assert before.tools.max_rounds == 10
        path.write_text("[tools]\nmax_rounds = 30\n")
        with config as after:
            assert after.tools.max_rounds == 30
        assert before.tools.max_rounds == 10


def test_a_build_with_the_gil_enabled_is_refused(monkeypatch):
    monkeypatch.setattr(sys, "_is_gil_enabled", lambda: True)

    with pytest.raises(SystemExit) as refusal:
        require_free_threading()

    assert "free-threaded" in str(refusal.value)

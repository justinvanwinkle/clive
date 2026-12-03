import io
import json
import threading
from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer

import pytest

from clive.app import _configured_ais
from clive.app import _create_provider
from clive.app import _meta_server_models
from clive.app import _select_model
from clive.auth import NotAuthenticated
from clive.configuration import load_config
from clive.models import list_models
from clive.providers.general import ApiKeyAuth
from clive.providers.http import Cancellation
from clive.providers.meta_auth import MetaAuth
from clive.providers.meta_auth import MetaCredentialStore


def bearer(token):
    return "Bearer " + token


def configured(tmp_path, text=""):
    path = tmp_path / "clive.toml"
    path.write_text(text)
    with load_config(path, workspace=tmp_path) as config:
        return config


def test_meta_subscription_is_default_without_key_fallback(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("META_API_KEY", "paid-key-must-not-be-used")
    config = configured(tmp_path, 'provider = "meta"\n')
    provider = _create_provider(config, "meta")
    with provider.client(system_prompt="") as client:
        assert isinstance(client.auth, MetaAuth)
        assert client.provider == "meta"
        assert client.model == "muse-wonder-full-1.0"
        assert client.supports_tools
        assert not client.auth.is_authenticated
        with pytest.raises(NotAuthenticated):
            client.auth.valid_api_key()


@pytest.mark.parametrize("variable", ["META_API_KEY", "META_MODEL_API_KEY"])
def test_meta_api_key_mode_uses_environment(tmp_path, monkeypatch, variable):
    monkeypatch.delenv("META_API_KEY", raising=False)
    monkeypatch.delenv("META_MODEL_API_KEY", raising=False)
    monkeypatch.setenv(variable, "test-api-key")
    config = configured(tmp_path, '[meta]\nauthentication = "api_key"\n')
    with _create_provider(config, "meta").client(system_prompt="") as client:
        assert isinstance(client.auth, ApiKeyAuth)
        assert client.auth.billing_mode == "metered"
        assert client.auth.valid_api_key() == "test-api-key"


def test_meta_model_selection_updates_primary_and_client(tmp_path):
    config = configured(tmp_path)
    selected = _select_model(config, "meta/muse-wonder-1.0")
    assert selected.provider == "meta"
    assert selected.model == "muse-wonder-1.0"
    assert _configured_ais(config, selected)[0]["model"] == "muse-wonder-1.0"
    provider = _create_provider(config, selected.provider)
    with provider.client(model=selected.model, system_prompt="") as client:
        assert client.model == "muse-wonder-1.0"
    assert config.meta.model == "muse-wonder-full-1.0"


def test_existing_dynamic_meta_configuration_is_preserved(tmp_path):
    config = configured(
        tmp_path,
        'provider = "meta"\n[providers.meta]\n'
        'protocol = "openai-responses"\n'
        'endpoint = "https://private.example/responses"\n'
        'model = "private-model"\napi_key = "private-key"\n',
    )
    assert config.providers.meta.model == "private-model"
    with _create_provider(config, "meta").client(system_prompt="") as client:
        assert client.model == "private-model"
        assert client.auth.billing_mode == "metered"
        assert client.auth.valid_api_key() == "private-key"


@pytest.mark.parametrize(
    ("alias", "model"),
    [("wonder", "muse-wonder-1.0"), ("wonder-full", "muse-wonder-full-1.0")],
)
def test_meta_wonder_aliases_select_subscription_models(tmp_path, alias, model):
    config = configured(tmp_path)
    selected = _select_model(config, alias)
    assert selected.provider == "meta"
    assert selected.model == model
    provider = _create_provider(config, selected.provider)
    with provider.client(model=selected.model, system_prompt="") as client:
        assert isinstance(client.auth, MetaAuth)
        assert client.model == model


class Catalog:
    def models(self, provider, fallback):
        assert provider == "meta"
        assert fallback is None
        return ("catalog-only-model",)


def test_meta_model_listing_uses_catalog_without_auth(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    config = configured(tmp_path)
    provider = _create_provider(config, "meta", catalog=Catalog())
    assert list_models({"meta": provider}) == ["meta/catalog-only-model"]


class KeyAuth:
    def valid_api_key(self):
        return "server-key"


def test_meta_server_models_reads_model_ids():
    seen = []

    def open_request(request, timeout):
        seen.append((request, timeout))
        payload = {
            "object": "list",
            "data": [
                {"id": "muse-wonder-full-1.0", "object": "model"},
                {"id": "muse-wonder-1.0", "object": "model"},
            ],
        }
        return io.BytesIO(json.dumps(payload).encode())

    models = _meta_server_models(
        KeyAuth(),
        "https://example.test/v1/responses",
        7,
        opener=open_request,
        cancel=Cancellation(),
    )
    request, timeout = seen[0]
    assert request.full_url == "https://example.test/v1/models"
    assert request.get_header("Authorization") == bearer("server-key")
    assert timeout == 7
    assert models == ("muse-wonder-full-1.0", "muse-wonder-1.0")


@pytest.mark.parametrize(
    "payload",
    [
        {"data": "not-a-list"},
        {"data": [{"object": "model"}]},
        {"data": [{"id": ""}]},
        {"data": [{"id": 3}]},
    ],
)
def test_meta_server_models_rejects_malformed_payload(payload):
    def open_request(_request, timeout):
        assert timeout == 7
        return io.BytesIO(json.dumps(payload).encode())

    with pytest.raises(ValueError, match="Meta model list"):
        _meta_server_models(
            KeyAuth(),
            "https://example.test/v1/responses",
            7,
            opener=open_request,
            cancel=Cancellation(),
        )


def test_meta_model_listing_uses_account_server(tmp_path, monkeypatch):
    class Handler(BaseHTTPRequestHandler):
        def _json(self, payload):
            response = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            assert self.path == "/key"
            assert self.headers["Authorization"] == bearer("account-token")
            self._json({
                "api_key": "minted-key",
                "base_url": "https://api.meta.ai/v1",
                "is_subs_active": True,
            })

        def do_GET(self):
            assert self.path == "/v1/models"
            assert self.headers["Authorization"] == bearer("minted-key")
            self._json({
                "object": "list",
                "data": [
                    {"id": "muse-wonder-full-1.0"},
                    {"id": "muse-wonder-1.0"},
                    {"id": "sam-3.1"},
                    {"id": "muse-voice-transcribe-1.0"},
                ],
            })

        def log_message(self, format, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        data_root = tmp_path / "data"
        monkeypatch.setenv("XDG_DATA_HOME", str(data_root))
        store = MetaCredentialStore.default()
        store.save({
            "access_token": "account-token",
            "refresh_token": "",
            "expires_at": 0,
            "api_key": "",
            "base_url": "",
            "subs_active": True,
        })
        base = f"http://127.0.0.1:{server.server_port}"
        config = configured(
            tmp_path,
            f'[meta]\nendpoint = "{base}/v1/responses"\n'
            f'[meta.oauth]\nmint_url = "{base}/key"\n',
        )
        provider = _create_provider(config, "meta")
        assert list_models({"meta": provider}) == [
            "meta/muse-wonder-1.0",
            "meta/muse-wonder-full-1.0",
        ]
        assert "meta/sam-3.1" in list_models({"meta": provider}, all=True)
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
    assert not thread.is_alive()


@pytest.mark.parametrize("authentication", ["", "oauth", "automatic"])
def test_meta_invalid_authentication_rejected(tmp_path, authentication):
    with pytest.raises(ValueError, match=r"meta\.authentication"):
        configured(tmp_path, f'[meta]\nauthentication = "{authentication}"\n')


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
def test_meta_nonpositive_oauth_limits_rejected(tmp_path, setting, value):
    with pytest.raises(ValueError, match=rf"meta\.oauth\.{setting}"):
        configured(tmp_path, f"[meta.oauth]\n{setting} = {value}\n")


@pytest.mark.parametrize("field", ["endpoint", "model", "reasoning_effort"])
def test_meta_empty_settings_rejected(tmp_path, field):
    with pytest.raises(ValueError, match=rf"meta\.{field}"):
        configured(tmp_path, f'[meta]\n{field} = ""\n')

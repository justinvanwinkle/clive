import gzip
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from urllib.error import URLError
from urllib.request import build_opener
from urllib.request import ProxyHandler
from urllib.request import Request

import pytest

from clive.app import _compose_tools
from clive.app import _meta_server_models
from clive.app import ModelCatalog
from clive.configuration import load_config
from clive.models import list_models
from clive.models import ModelsTool
from clive.providers.codex_auth import CredentialStore
from clive.providers.effort import resolve_effort
from clive.providers.http import Cancellation
from clive.session.ownership import ResourceOwner
from clive.tools.execution import ToolWork
from clive.tools.result import ToolResult
from clive.worker_thread import Shutdown
from tests.providers.http_support import running_server
from tests.tool_server import execute_tool
from tests.tool_server import run_tool


@contextmanager
def serving_catalog(body, encoding, *, on_request=None, aliases=None):
    wire_body = gzip.compress(body) if encoding == "gzip" else body

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if on_request is not None:
                on_request()
            if self.headers.get("Accept-Encoding") != "gzip":
                self.send_error(406, "catalog request must accept gzip")
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(wire_body)))
            if encoding is not None:
                self.send_header("Content-Encoding", encoding)
            self.end_headers()
            self.wfile.write(wire_body)

        def log_message(self, format, *args):
            pass

    with running_server(Handler, timeout=2) as url:
        transport = build_opener(ProxyHandler({}))

        def open_catalog(request, *, timeout):
            # Preserve the catalog's HTTPS validation while routing this
            # transport test through the real loopback server.
            local = Request(f"{url}/api.json", headers=dict(request.headers))
            return transport.open(local, timeout=timeout)

        yield ModelCatalog(
            "https://catalog.example/api.json",
            1,
            provider_aliases=(
                aliases if aliases is not None else {"codex": "openai"}
            ),
            opener=open_catalog,
            cancel=Cancellation(),
        )


def test_catalog_aliases_merge_for_listing_and_metadata(tmp_path):
    path = tmp_path / "user.toml"
    path.write_text('models.provider_aliases.local = "vendor"')
    project = tmp_path / ".clive"
    project.mkdir()
    (project / ".clive.toml").write_text(
        'models.provider_aliases.codex = "vendor"'
    )
    with load_config(path, workspace=tmp_path) as config:
        aliases = config.models.provider_aliases.as_dict()
    body = b'{"vendor":{"models":{"special":{"id":"special"}}}}'
    with serving_catalog(body, None, aliases=aliases) as catalog:
        for provider in ("codex", "local", "vendor"):
            assert catalog.models(provider, None) == ("special",)
            assert catalog.model(provider, "special")["id"] == "special"


@pytest.mark.parametrize("encoding", ["gzip", "identity", None])
def test_catalog_compressed_and_plain_responses_list_models(encoding):
    document = {"anthropic": {"models": {"claude-haiku-5-5": {}}}}
    with serving_catalog(json.dumps(document).encode(), encoding) as catalog:
        assert catalog.models("anthropic", None) == ("claude-haiku-5-5",)


def test_catalog_unsupported_content_encoding_reports_error():
    with serving_catalog(b"{}", "br") as catalog:
        with pytest.raises(ValueError, match="unsupported model catalog"):
            catalog.models("anthropic", None)


@pytest.mark.parametrize("provider", ["codex", "openai"])
@pytest.mark.parametrize("model", ["gpt-6.2-astra", "gpt-6.2-sol"])
def test_new_openai_models_work_before_catalog_update(provider, model):
    body = json.dumps({"openai": {"models": {"gpt-6-luna": {}}}}).encode()

    with serving_catalog(body, "identity") as catalog:
        assert model in catalog.models(provider, None)
        assert catalog.context_window(provider, model) == 1_050_000
        metadata = catalog.model(provider, model)
        assert metadata["reasoning"] is True
        assert (
            resolve_effort("custom", model, "none", metadata=metadata) == "low"
        )
        metadata["limit"]["context"] = 1
        assert catalog.context_window(provider, model) == 1_050_000


def test_catalog_timeout_uses_release_limit_only_for_openai():
    def timeout_catalog(_request, **_options):
        raise URLError(TimeoutError("TLS handshake timed out"))

    catalog = ModelCatalog(
        "https://catalog.example/api.json",
        1,
        provider_aliases={"codex": "openai"},
        opener=timeout_catalog,
        cancel=Cancellation(),
    )
    model = "gpt-6.3-astra@fast"
    assert catalog.context_window("codex", model) == 1_050_000
    with pytest.raises(ValueError, match="TLS handshake") as failure:
        catalog.context_window("codex", model, catalog_provider="vendor")
    assert 'models.context_windows."codex/gpt-6.3-astra"' in str(failure.value)


def test_openai_catalog_metadata_takes_precedence_over_release_fallback():
    document = {
        "openai": {"models": {"gpt-6.2-sol": {"limit": {"context": 2_000_000}}}}
    }

    with serving_catalog(json.dumps(document).encode(), "identity") as catalog:
        assert catalog.context_window("codex", "gpt-6.2-sol") == 2_000_000


@pytest.mark.parametrize("suffix", ["@fast", "@ultrafast"])
def test_codex_speed_selection_uses_base_model_capabilities(suffix):
    base = "gpt-6.2-sol"
    model = f"{base}{suffix}"
    document = {"openai": {"models": {base: {"limit": {"context": 123_000}}}}}

    with serving_catalog(json.dumps(document).encode(), "identity") as catalog:
        assert catalog.context_window("codex", model) == 123_000
        assert resolve_effort("codex", model, "none") == "low"


def test_concurrent_catalog_readers_share_one_loaded_document():
    document = {
        "anthropic": {
            "models": {"claude-test": {"limit": {"context": 128_000}}}
        }
    }
    body = json.dumps(document).encode()
    request_count = [0]
    request_lock = threading.Lock()
    second_request = threading.Event()

    def record_request():
        with request_lock:
            request_count[0] += 1
            count = request_count[0]
            is_second_request = count == 2
        if is_second_request:
            second_request.set()
        elif count == 1:
            second_request.wait(timeout=0.2)

    with serving_catalog(
        body, "identity", on_request=record_request
    ) as catalog:
        ready = threading.Barrier(3)

        def lookup():
            ready.wait(timeout=1)
            return catalog.context_window("anthropic", "claude-test")

        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(lookup)
            second = executor.submit(lookup)
            ready.wait(timeout=1)
            assert first.result(timeout=2) == 128_000
            assert second.result(timeout=2) == 128_000

    assert request_count[0] == 1


def test_catalog_context_window_error_key_uses_configured_provider_alias():
    document = {
        "anthropic": {
            "models": {"claude-test": {"limit": {"context": 128_000}}}
        }
    }
    body = json.dumps(document).encode()

    with serving_catalog(body, "identity") as catalog:
        assert (
            catalog.context_window(
                "custom", "claude-test", catalog_provider="anthropic"
            )
            == 128_000
        )


@pytest.mark.parametrize("context_window", [None, 0, -1, True, 128.0, "128000"])
def test_catalog_rejects_missing_or_invalid_context_window(context_window):
    model = (
        {} if context_window is None else {"limit": {"context": context_window}}
    )
    body = json.dumps({"anthropic": {"models": {"claude-test": model}}})
    override = 'models.context_windows."anthropic/claude-test"'

    with serving_catalog(body.encode(), "identity") as catalog:
        with pytest.raises(ValueError) as failure:
            catalog.context_window("anthropic", "claude-test")

    assert "anthropic/claude-test" in str(failure.value)
    assert override in str(failure.value)


class Models:
    def __init__(self, *names):
        self.names = names

    def model_names(self):
        return self.names


@pytest.mark.parametrize(
    "arguments",
    [
        {"all": "false"},
        {"all": 0},
        {"provider": None},
        {"provider": ""},
        {"provider": []},
        {"extra": True},
    ],
)
def test_models_tool_rejects_invalid_arguments_before_listing(arguments):
    def listing(*_args, **_kwargs):
        pytest.fail("invalid input reached catalog")

    assert execute_tool(ModelsTool(listing), arguments).failed


def test_models_tool_defaults_and_presentation():
    received = []

    def listing(provider, *, all, cancel):
        assert not cancel.is_cancelled
        received.append((provider, all))
        return ["codex/gpt-6-astra"]

    tool = ModelsTool(listing)
    result = execute_tool(tool, {})
    assert received == [(None, False)]
    assert result.details == {"models": ["codex/gpt-6-astra"]}
    assert tool.present({}, result).payload == ("codex/gpt-6-astra")
    rejected = ToolResult('{"rejected_tool_result":{}}')
    assert tool.present({}, rejected).payload == ('{"rejected_tool_result":{}}')
    malformed = ToolResult("malformed result")
    assert tool.present({}, malformed).payload == "malformed result"


def test_models_tool_reports_catalog_failure_and_cancellation():
    def listing(*_args, **_kwargs):
        message = "catalog offline"
        raise OSError(message)

    tool = ModelsTool(listing)
    work = ToolWork(tool, None, shutdown=Shutdown())
    result, _, _ = work.run(Cancellation())
    assert result.failed
    assert "catalog offline" in result.text
    cancel = Cancellation()
    cancel.cancel()
    result, _, _ = work.run(cancel)
    assert result.failed
    assert "interrupted" in result.text


def test_invocation_discards_models_returned_after_cancellation():
    cancel = Cancellation()

    def listing(*_args, **_kwargs):
        cancel.cancel()
        return ["codex/late"]

    work = ToolWork(ModelsTool(listing), None, shutdown=Shutdown())
    result, status, _ = work.run(cancel)
    assert status == "error"
    assert "interrupted" in result.text
    assert "codex/late" not in result.text


def test_models_cancellation_wakes_blocked_http_read():
    started = threading.Event()
    release = threading.Event()
    cancel = Cancellation()

    class Auth:
        def valid_api_key(self):
            return "test-key"

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            started.set()
            release.wait(timeout=5)

    with running_server(Handler, timeout=5) as url:
        endpoint = f"{url}/v1/responses"

        def listing(_provider, *, all, cancel):
            assert not all
            return _meta_server_models(Auth(), endpoint, 5, cancel=cancel)

        work = ToolWork(ModelsTool(listing), None, shutdown=Shutdown())
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(work.run, cancel)
            try:
                assert started.wait(timeout=2)
                cancel.cancel()
                result, status, _ = pending.result(timeout=2)
                assert status == "error"
                assert "interrupted" in result.text
            finally:
                release.set()


def test_suppression_hides_retired_lineage_and_dated_snapshots():
    providers = {
        "codex": Models("gpt-4o", "gpt-4o-2024-08-06", "gpt-6.2-astra"),
        "anthropic": Models("claude-3-5-sonnet-20241022", "claude-sonnet-5-5"),
    }
    assert list_models(providers) == [
        "anthropic/claude-sonnet-5-5",
        "codex/gpt-6.2-astra",
    ]


def test_all_restores_every_catalog_entry_without_mutating_provider():
    provider = Models("gpt-6.2-astra", "gpt-4o")
    providers = {"codex": provider}
    assert list_models(providers, all=True) == [
        "codex/gpt-4o",
        "codex/gpt-6.2-astra",
    ]
    assert list_models(providers) == ["codex/gpt-6.2-astra"]
    assert provider.names == ("gpt-6.2-astra", "gpt-4o")


def test_unknown_models_and_distinct_budget_variants_are_kept():
    providers = {
        "openai": Models("gpt-6-luna", "gpt-4o-special", "gpt-6.2-astra"),
        "custom": Models("gpt-4o", "ancient-but-useful"),
    }
    assert list_models(providers) == [
        "custom/ancient-but-useful",
        "custom/gpt-4o",
        "openai/gpt-4o-special",
        "openai/gpt-6-luna",
        "openai/gpt-6.2-astra",
    ]


def test_provider_filter_and_empty_results():
    providers = {"codex": Models("gpt-4o"), "custom": Models("mine")}
    assert list_models(providers, "codex") == []
    assert list_models(providers, "custom") == ["custom/mine"]
    assert list_models({}) == []
    with pytest.raises(ValueError, match="unsupported provider"):
        list_models(providers, "missing")


def test_xai_shortlist_preserves_budget_roles_and_all_restores_catalog():
    visible = ("grok-4.7", "grok-4.3", "grok-build-0.1", "grok-future")
    hidden = (
        "grok-4.5",
        "grok-4.6",
        "grok-4.6-latest",
        "grok-4.20-0309-reasoning",
        "grok-4.20-0309-non-reasoning",
        "grok-4.20-multi-agent-0309",
        "grok-code-fast-1",
        "grok-code-fast-1-0825",
        "grok-code-fast",
        "grok-build-latest",
        "grok-imagine-image",
        "grok-imagine-image-quality",
        "grok-imagine-video",
        "grok-imagine-video-1.5",
        "grok-voice-future",
    )
    providers = {"xai": Models(*visible, *hidden)}
    assert list_models(providers, "xai") == [
        f"xai/{model}" for model in sorted(visible)
    ]
    assert list_models(providers, "xai", all=True) == [
        f"xai/{model}" for model in sorted((*visible, *hidden))
    ]


@pytest.mark.parametrize(
    ("provider", "hidden", "visible"),
    [
        (
            "anthropic",
            (
                "claude-fable-5 claude-haiku-4-5 "
                "claude-haiku-4-5-20251001 claude-opus-5 "
                "claude-sonnet-5"
            ),
            (
                "claude-fable-5-1 claude-haiku-5-5 claude-opus-5-5 "
                "claude-sonnet-5-5"
            ),
        ),
        (
            "codex",
            (
                "gpt-5 gpt-5-mini gpt-5-nano gpt-5-pro gpt-5.1 gpt-5.2 "
                "gpt-5.2-chat-latest gpt-5.2-pro gpt-5.3-chat-latest "
                "gpt-5.3-codex gpt-5.3-codex-spark gpt-5.4 "
                "gpt-5.4-mini gpt-5.4-nano gpt-5.4-pro "
                "gpt-5.5 gpt-5.5-pro gpt-5.6 gpt-5.6-luna gpt-5.6-sol "
                "gpt-5.6-terra "
                "gpt-6-sol gpt-6-astra "
                "chatgpt-image-latest gpt-image-1 "
                "gpt-image-1-mini gpt-image-1.5 gpt-image-2 gpt-realtime-2.1 "
                "text-embedding-3-large text-embedding-3-small "
                "text-embedding-ada-002"
            ),
            "gpt-6.2-astra gpt-6.2-sol gpt-6.1-sol gpt-6.1-terra gpt-6-luna",
        ),
        (
            "mistral",
            (
                "codestral-latest devstral-2512 devstral-latest "
                "devstral-medium-2507 devstral-medium-latest "
                "devstral-small-2505 devstral-small-2507 "
                "labs-devstral-small-2512 magistral-medium-latest "
                "magistral-small ministral-3b-latest ministral-8b-latest "
                "mistral-embed "
                "mistral-large-2411 mistral-large-2512 mistral-large-latest "
                "mistral-medium-2505 mistral-medium-2508 mistral-medium-2604 "
                "mistral-nemo mistral-small-2506 mistral-small-2603 "
                "mistral-small-latest open-mistral-7b open-mistral-nemo "
                "open-mixtral-8x22b open-mixtral-8x7b "
                "pixtral-12b pixtral-large-latest voxtral-mini-latest "
                "voxtral-mini-tts-latest voxtral-small-latest zai-glm-5-2"
            ),
            "mistral-medium-latest",
        ),
        (
            "zai-coding-plan",
            "glm-5-turbo",
            "glm-5.3 glm-5.3-flash glm-5.3-highspeed",
        ),
        (
            "deepseek",
            "",
            ("deepseek-v4-flash deepseek-v4-flash-vision-exp deepseek-v4-pro"),
        ),
        ("meta", "", "muse-spark-1.3 muse-spark-1.3-contributor"),
        (
            "bailian-token-plan",
            (
                "deepseek-v3.2 deepseek-v4-flash deepseek-v4-flash-0731 "
                "deepseek-v4-pro-0813 glm-5 glm-5.1 glm-5.2 kimi-k2.5 "
                "kimi-k2.6 qwen3.6-flash qwen3.6-plus qwen3.7-max "
                "qwen3.7-plus happyhorse-1.1-i2v happyhorse-1.1-r2v "
                "happyhorse-1.1-t2v qwen-image-2.0 qwen-image-2.0-pro "
                "wan2.7-image wan2.7-image-pro"
            ),
            (
                "MiniMax-M2.5 deepseek-v4-pro deepseek-v4.1-flash glm-5.3 "
                "kimi-k2.7-code qwen3.8-flash qwen3.8-max "
                "qwen3.8-max-preview"
            ),
        ),
    ],
    ids=["anthropic", "codex", "mistral", "zai", "deepseek", "meta", "qwen"],
)
def test_approved_cut_and_all_restore_exact_catalog(provider, hidden, visible):
    catalog = Models(*hidden.split(), *visible.split())
    providers = {provider: catalog}
    assert list_models(providers) == [
        f"{provider}/{name}" for name in sorted(visible.split())
    ]
    assert list_models(providers, all=True) == [
        f"{provider}/{name}" for name in sorted(catalog.names)
    ]


def test_known_non_agent_families_are_hidden_without_hiding_future_agents():
    providers = {
        "codex": Models(
            "gpt-image-99", "text-embedding-99", "gpt-realtime-99", "gpt-7"
        )
    }
    assert list_models(providers) == ["codex/gpt-7"]


def test_google_eclipsed_models_are_hidden_but_all_restores_them():
    hidden = (
        "gemini-2.5-pro",
        "gemini-2.5-flash",
        "gemini-2.5-flash-lite",
        "gemini-3-flash-preview",
        "gemini-3.1-flash-lite",
        "gemini-3.1-flash-lite-preview",
        "gemini-3.5-flash",
        "gemini-3.6-flash",
        "gemini-3.7-flash",
        "gemini-flash-latest",
        "gemini-flash-lite-latest",
        "gemini-3.1-flash-image",
        "gemini-3.1-flash-tts-preview",
        "gemini-embedding-99",
        "veo-99",
        "lyria-99",
        "deep-research-preview-04-2026",
        "gemma-4-26b-a4b-it",
        "gemma-4-31b-it",
        "gemma-99-it",
        "gemini-3.1-pro-preview-customtools",
    )
    visible = (
        "gemini-3.8-flash",
        "gemini-3.5-flash-lite",
        "gemini-3.1-pro-preview",
        "gemini-4-flash",
    )
    providers = {"google": Models(*hidden, *visible)}
    assert list_models(providers) == [
        f"google/{name}" for name in sorted(visible)
    ]
    assert list_models(providers, all=True) == [
        f"google/{name}" for name in sorted((*hidden, *visible))
    ]


@pytest.mark.parametrize("include_all", [False, True])
def test_composed_models_tool_is_advertised_and_callable(
    tmp_path, monkeypatch, request, include_all
):
    class Catalog:
        def __init__(self, _url, timeout, *, provider_aliases, cancel):
            assert provider_aliases["codex"] == "openai"
            assert timeout == 20
            assert not cancel.is_cancelled

        def models(self, provider, _fallback):
            assert provider == "codex"
            return ("gpt-4o", "gpt-6.2-astra")

    class ToolModelClient:
        supports_tools = True

    monkeypatch.setattr("clive.app.ModelCatalog", Catalog)
    path = tmp_path / "config.toml"
    path.write_text("")
    shutdown = Shutdown()
    request.addfinalizer(shutdown.close)
    owner = ResourceOwner()
    request.addfinalizer(owner.close)
    with load_config(path) as config:
        client, _modes, _external = _compose_tools(
            config,
            ToolModelClient(),
            tmp_path,
            None,
            shutdown,
            owner=owner,
            codex_store=CredentialStore(tmp_path / "codex-auth.json"),
        )
        definitions = {tool["name"]: tool for tool in client.responses_tools()}
        assert "models" in definitions
        schema = definitions["models"]["parameters"]
        assert schema["properties"]["all"]["default"] is False
        assert "expect" in schema["required"]
        output = run_tool(
            client,
            "models",
            {
                "key": "list-models",
                "provider": "codex",
                "all": include_all,
                "expect": {"expected_lines": 100},
            },
        )
        assert json.loads(output.text)["models"] == (
            ["codex/gpt-4o", "codex/gpt-6.2-astra"]
            if include_all
            else ["codex/gpt-6.2-astra"]
        )

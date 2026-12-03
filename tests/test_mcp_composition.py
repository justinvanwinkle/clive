import json
import sys

import pytest

from clive.app import _create_mcp_service
from clive.app import _mcp_utility_clients
from clive.app import _openai_subscription_servers
from clive.configuration import load_config
from clive.constants import MCP_CATALOG_DIRECTORY
from clive.providers.codex_auth import Credentials
from clive.providers.codex_auth import CredentialStore
from clive.providers.http import Cancellation
from clive.session.ownership import ResourceOwner
from clive.tools.mcp import McpConnectionCatalog
from clive.tools.mcp_cache import McpCatalogCache
from clive.worker_thread import Shutdown


def test_mcp_catalog_settings_merge_user_and_project_overrides(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        "[mcp.catalog]\nfreshness_seconds = 120.0\n"
        "[mcp.utility]\nmodel = 'test-summary-model'\n"
    )
    project = tmp_path / ".clive" / ".clive.toml"
    project.parent.mkdir()
    project.write_text(
        "[mcp.catalog]\ntimeout_seconds = 9.0\n"
        "[mcp.utility]\nreasoning_effort = 'minimal'\n"
    )

    with load_config(path, workspace=tmp_path) as config:
        assert config.mcp.catalog.freshness_seconds == 120.0
        assert config.mcp.catalog.timeout_seconds == 9.0
        assert config.mcp.utility.model == "test-summary-model"
        assert config.mcp.utility.reasoning_effort == "minimal"


@pytest.mark.parametrize(
    ("section", "setting"),
    [
        ("catalog", "freshness_seconds"),
        ("catalog", "timeout_seconds"),
        ("utility", "timeout_seconds"),
    ],
)
@pytest.mark.parametrize("value", ["0.0", "-1.0", "inf", "-inf", "nan"])
def test_mcp_durations_reject_nonpositive_and_nonfinite_values(
    tmp_path, section, setting, value
):
    path = tmp_path / "config.toml"
    path.write_text(f"[mcp.{section}]\n{setting} = {value}\n")

    with pytest.raises(ValueError, match=rf"mcp\.{section}\.{setting}"):
        load_config(path, workspace=tmp_path)


@pytest.mark.parametrize(
    ("section", "setting"),
    [
        ("catalog", "freshness_seconds"),
        ("catalog", "timeout_seconds"),
        ("utility", "timeout_seconds"),
    ],
)
@pytest.mark.parametrize("value", ["true", '"1.0"'])
def test_mcp_durations_reject_wrong_types(tmp_path, section, setting, value):
    path = tmp_path / "config.toml"
    path.write_text(f"[mcp.{section}]\n{setting} = {value}\n")

    with pytest.raises(TypeError, match=rf"mcp\.{section}\.{setting}"):
        load_config(path, workspace=tmp_path)


@pytest.mark.parametrize("model", ["", "   "])
def test_mcp_utility_model_rejects_empty_selection(tmp_path, model):
    path = tmp_path / "config.toml"
    path.write_text(f"[mcp.utility]\nmodel = '{model}'\n")

    with pytest.raises(ValueError, match=r"mcp\.utility\.model"):
        load_config(path, workspace=tmp_path)


def test_mcp_utility_provider_rejects_unconfigured_provider(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("[mcp.utility]\nprovider = 'missing-provider'\n")

    with pytest.raises(ValueError, match=r"mcp\.utility\.provider"):
        load_config(path, workspace=tmp_path)


def test_mcp_utility_factory_uses_selected_provider_model_and_effort(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        "[providers.summary]\n"
        "protocol = 'openai-responses'\n"
        "endpoint = 'https://example.test/responses'\n"
        "model = 'provider-default'\n"
        "api_key = 'test-only-key'\n"
        "[mcp.utility]\n"
        "provider = 'summary'\n"
        "model = 'selected-summary-model'\n"
        "reasoning_effort = 'minimal'\n"
    )
    with load_config(path, workspace=tmp_path) as config:
        factory = _mcp_utility_clients(config)
        with factory() as client, factory() as other:
            assert client.provider == "summary"
            assert client.model == "selected-summary-model"
            assert client.reasoning_effort == "minimal"
            assert client._client is not other._client
            assert client._client.auth is other._client.auth


class BriefSummarizer:
    def summarize(self, tools, cancel):
        del cancel
        return {tool["name"]: tool["description"] for tool in tools}


def configure_local_catalog(tmp_path):
    catalog = tmp_path / "tools.json"
    catalog.write_text("[]")
    server = tmp_path / "server.py"
    server.write_text(
        "import json, pathlib, sys\n"
        "catalog = pathlib.Path(sys.argv[1])\n"
        "for line in sys.stdin:\n"
        " request = json.loads(line)\n"
        " if 'id' not in request: continue\n"
        " if request['method'] == 'initialize':\n"
        "  result = {'protocolVersion': '2025-06-18', "
        "'capabilities': {'tools': {}}, 'serverInfo': {'name': 'test'}}\n"
        " elif request['method'] == 'tools/list':\n"
        "  result = {'tools': json.loads(catalog.read_text())}\n"
        " else:\n"
        "  result = {'content': [{'type': 'text', 'text': 'called'}]}\n"
        " print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], "
        "'result': result}), flush=True)\n"
    )
    path = tmp_path / "config.toml"
    command = json.dumps([sys.executable, str(server), str(catalog)])
    path.write_text(
        "[mcps.docs]\ntype = 'local'\nenabled = true\n"
        f"timeout_seconds = 2\ncommand = {command}\n"
    )
    return path, catalog


def test_openai_subscription_servers_follow_configured_account(tmp_path):
    store = CredentialStore(tmp_path / "auth.json")
    config_path = tmp_path / "config.toml"
    config_path.write_text("")
    with load_config(config_path, workspace=tmp_path) as config:
        assert _openai_subscription_servers(config, store) == ({}, {})
        store.save(Credentials("token", "refresh", "account-1", 9999999999))
        definitions, auths = _openai_subscription_servers(config, store)
        assert set(definitions) == {"openai_apps", "openai_tools"}
        assert definitions["openai_apps"]["url"] == (
            "https://chatgpt.com/backend-api/ps/mcp"
        )
        assert definitions["openai_tools"]["command"][-2:] == [
            "--account-id",
            "account-1",
        ]
        assert all(
            auth.matches_account(account) for auth, account in auths.values()
        )
        store.delete()
        assert _openai_subscription_servers(config, store) == ({}, {})


def test_invalid_codex_credentials_do_not_prevent_other_mcp_startup(tmp_path):
    store = CredentialStore(tmp_path / "auth.json")
    (tmp_path / "auth.json").write_text("invalid JSON")
    config_path = tmp_path / "config.toml"
    config_path.write_text("")
    with load_config(config_path, workspace=tmp_path) as config:
        assert _openai_subscription_servers(config, store) == ({}, {})


def test_mcp_composition_preserves_session_index_after_catalog_refresh(
    tmp_path,
):
    path, catalog = configure_local_catalog(tmp_path)
    codex_store = CredentialStore(tmp_path / "test-auth.json")
    cache_root = tmp_path / "cache"
    session = tmp_path / "session"
    session.mkdir()
    with (
        load_config(path, workspace=tmp_path) as config,
        Shutdown() as shutdown,
    ):
        # An empty catalog initializes the real cache without calling a model.
        initial_owner = ResourceOwner()
        try:
            initial = _create_mcp_service(
                config,
                shutdown,
                workspace=tmp_path,
                owner=initial_owner,
                cache_root=cache_root,
                codex_store=codex_store,
            )
            initial.wait_for_catalogs(3)
        finally:
            initial_owner.close()
        (cache_path,) = (cache_root / MCP_CATALOG_DIRECTORY).glob("*.json")
        identity = {
            "server": "docs",
            "configuration": config.mcps.docs.as_dict(),
            "workspace": str(tmp_path.resolve()),
        }
        cache = McpCatalogCache(
            cache_path,
            identity,
            BriefSummarizer(),
            freshness_seconds=config.mcp.catalog.freshness_seconds,
            wait_poll_seconds=config.timeouts.managed_lock_poll_seconds,
        )
        first_tools = [
            {
                "name": "lookup",
                "description": "Find the cached orchard reference material.",
                "inputSchema": {"type": "object"},
            }
        ]
        catalog.write_text(json.dumps(first_tools))
        first_generation = McpConnectionCatalog(None, first_tools)
        cache.refresh(
            first_generation.definitions,
            Cancellation(),
            generation=first_generation,
            timeout_seconds=2,
        )
        session_owner = ResourceOwner()
        try:
            service = _create_mcp_service(
                config,
                shutdown,
                workspace=tmp_path,
                owner=session_owner,
                cache_root=cache_root,
                session_directory=session,
                codex_store=codex_store,
            )
            before = service.responses_tools()
            original_index = service.startup_index
            assert "orchard" in original_index
            service.wait_for_catalogs(3)
            assert service.responses_tools() == before
        finally:
            session_owner.close()

        next_tools = [
            {
                "name": "lookup",
                "description": "Find the revised astronomy reference material.",
                "inputSchema": {"type": "object"},
            }
        ]
        catalog.write_text(json.dumps(next_tools))
        next_generation = McpConnectionCatalog(None, next_tools)
        cache.refresh(
            next_generation.definitions,
            Cancellation(),
            generation=next_generation,
            timeout_seconds=2,
        )
        resumed_owner = ResourceOwner()
        try:
            resumed = _create_mcp_service(
                config,
                shutdown,
                workspace=tmp_path,
                owner=resumed_owner,
                cache_root=cache_root,
                session_directory=session,
                codex_store=codex_store,
            )
            resumed.wait_for_catalogs(3)
            assert resumed.startup_index == original_index
            assert resumed.responses_tools() == before
        finally:
            resumed_owner.close()

        fresh_owner = ResourceOwner()
        try:
            fresh = _create_mcp_service(
                config,
                shutdown,
                workspace=tmp_path,
                owner=fresh_owner,
                cache_root=cache_root,
                codex_store=codex_store,
            )
            assert "astronomy" in fresh.startup_index
            assert "orchard" not in fresh.startup_index
            fresh.wait_for_catalogs(3)
        finally:
            fresh_owner.close()

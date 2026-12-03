import io
import json
import sys
from contextlib import contextmanager

import pytest

from clive.app import _create_model_client
from clive.app import SubagentResources
from clive.configuration import load_config
from clive.providers.http import Cancellation
from clive.providers.http import RequestCancelled
from clive.session.ownership import ResourceOwner
from clive.session.subagents import ForkRequest
from clive.terminal.screen import TerminalScreen
from clive.tools.mcp import McpAuthStore
from clive.worker_thread import Shutdown
from tests.mcp_support import live_arguments
from tests.mcp_support import mcp_service
from tests.tool_server import run_tool


def resource_config(tmp_path, extra=""):
    (tmp_path / "prompt.md").write_text("Shared system instructions.")
    path = tmp_path / "test-clive.toml"
    path.write_text(
        'system_prompt_file = "prompt.md"\n'
        "instruction_files = []\n"
        '[codex]\nreasoning_effort = "low"\n'
        "[tools]\ninstall_timeout_seconds = 2\n"
        "[timeouts]\nthread_shutdown_seconds = 1\n" + extra
    )
    with load_config(path, workspace=tmp_path) as config:
        return config


def resources_for(config, shutdown, external_client, screen=None):
    return SubagentResources(
        config,
        shutdown,
        (),
        external_client=external_client,
        terminal_screen=screen,
        prompt_cache_key="root-session-cache",
    )


@pytest.fixture
def owner():
    owner = ResourceOwner()
    try:
        yield owner
    finally:
        owner.close()


def test_same_provider_child_keeps_captured_model_effort_and_prompt(
    tmp_path, owner
):
    config = resource_config(tmp_path)
    with Shutdown() as shutdown:
        resources = resources_for(config, shutdown, None)
        with _create_model_client(
            config,
            prompt_cache_key="root-session-cache",
            provider=config.provider,
            model=None,
            owner=None,
            recorder=None,
        ) as parent:
            parent.set_reasoning_effort("high")
            fork = ForkRequest(parent, [], seed_poll_seconds=0.001)
            parent.set_reasoning_effort("minimal")
            child = resources.client(
                fork, "codex", "child-model", "child-agent", owner=owner
            )
            assert child is not parent
            assert child.provider == "codex"
            assert child.model == "child-model"
            assert child.reasoning_effort == "high"
            assert child.supports_tools
            assert child._implementation._system_prompt == (
                "Shared system instructions."
            )
            assert child._implementation._prompt_cache_key == (
                "root-session-cache-child-agent"
            )


@pytest.mark.parametrize(
    ("target", "protocol", "effort"),
    [
        ("anthropic", None, None),
        ("custom_chat", "openai-chat", "low"),
        ("custom_responses", "openai-responses", "low"),
        ("custom_messages", "anthropic", None),
    ],
)
def test_cross_provider_client_uses_target_defaults_without_network(
    tmp_path, target, protocol, effort, owner
):
    extra = ""
    if protocol is not None:
        extra = (
            f"[providers.{target}]\n"
            f'protocol = "{protocol}"\n'
            'endpoint = "https://example.invalid/llm"\n'
            'model = "configured-model"\n'
            'api_key_env = ["CLIVE_RESOURCE_TEST_KEY"]\n'
            'reasoning_effort = "low"\n'
        )
    config = resource_config(tmp_path, extra)
    with Shutdown() as shutdown:
        resources = resources_for(config, shutdown, None)
        assert target in resources.providers
        with _create_model_client(
            config,
            provider=config.provider,
            model=None,
            prompt_cache_key=None,
            owner=None,
            recorder=None,
        ) as parent:
            parent.set_reasoning_effort("high")
            fork = ForkRequest(parent, [], seed_poll_seconds=0.001)
            child = resources.client(
                fork, target, "org/child-model", "child-agent", owner=owner
            )
            assert child.provider == target
            assert child.model == "org/child-model"
            assert child.reasoning_effort == effort
            assert child.supports_tools
            assert child._implementation._system_prompt == (
                "Shared system instructions."
            )
            if protocol not in (None, "anthropic"):
                assert child._implementation._prompt_cache_key == (
                    "root-session-cache-child-agent"
                )


def test_cross_provider_codex_child_uses_its_own_cache_identity(
    tmp_path, owner
):
    config = resource_config(tmp_path)
    with Shutdown() as shutdown:
        resources = resources_for(config, shutdown, None)
        with _create_model_client(
            config,
            provider="anthropic",
            model=None,
            prompt_cache_key=None,
            owner=None,
            recorder=None,
        ) as parent:
            fork = ForkRequest(parent, [], seed_poll_seconds=0.001)
            child = resources.client(
                fork, "codex", "child-model", "child-agent", owner=owner
            )
            assert child.provider == "codex"
            assert child.reasoning_effort == "low"
            assert child._implementation._prompt_cache_key == (
                "root-session-cache-child-agent"
            )


def test_sibling_children_do_not_share_a_cache_identity(tmp_path, owner):
    # Siblings that shared one key competed for a single provider cache
    # slot, so each child's divergent continuation evicted the others and
    # only the common prefix ever stayed resident.
    config = resource_config(tmp_path)
    with Shutdown() as shutdown:
        resources = resources_for(config, shutdown, None)
        with _create_model_client(
            config,
            prompt_cache_key="root-session-cache",
            provider=config.provider,
            model=None,
            owner=None,
            recorder=None,
        ) as parent:
            fork = ForkRequest(parent, [], seed_poll_seconds=0.001)
            first = resources.client(fork, "codex", "m", "first", owner=owner)
            second = resources.client(fork, "codex", "m", "second", owner=owner)
            keys = {
                first._implementation._prompt_cache_key,
                second._implementation._prompt_cache_key,
                parent._implementation._prompt_cache_key,
            }
            assert keys == {
                "root-session-cache",
                "root-session-cache-first",
                "root-session-cache-second",
            }


@contextmanager
def local_mcp(tmp_path, shutdown):
    server = tmp_path / "mcp_server.py"
    server.write_text(
        "import json, os, sys\n"
        "def main():\n"
        "    for line in sys.stdin:\n"
        "        request = json.loads(line)\n"
        "        if 'id' not in request:\n"
        "            continue\n"
        "        if request['method'] == 'initialize':\n"
        "            result = {'protocolVersion': '2025-06-18',\n"
        "                      'capabilities': {'tools': {}},\n"
        "                      'serverInfo': {'name': 'test',\n"
        "                                     'version': '1'}}\n"
        "        elif request['method'] == 'tools/list':\n"
        "            result = {'tools': [{'name': 'identify',\n"
        "                      'inputSchema': {'type': 'object'}}]}\n"
        "        else:\n"
        "            result = {'content': [{'type': 'text',\n"
        "                      'text': str(os.getpid())}]}\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': request['id'],\n"
        "                          'result': result}), flush=True)\n"
        "main()\n"
    )
    client = mcp_service(
        {
            "local": {
                "type": "local",
                "enabled": True,
                "timeout_seconds": 2,
                "command": [sys.executable, str(server)],
            }
        },
        tmp_path,
        McpAuthStore(tmp_path / "auth.json"),
        shutdown=shutdown,
        shutdown_timeout_seconds=1,
        oauth_config={
            "callback_poll_seconds": 1.0,
            "refresh_margin_seconds": 30.0,
        },
    )
    try:
        client.wait_until_ready(2)
        yield client
    finally:
        client.close()


def call_arguments(key, **values):
    return {
        "key": key,
        "expect": {"expected_bytes": 10000, "expected_time": 2},
        **values,
    }


def identify_process(client, external, key):
    arguments = live_arguments(
        external, "local", "identify", **call_arguments(key)
    )
    return run_tool(client, "mcp_call", arguments)


def test_children_borrow_mcp_and_keep_artifacts_aliases_and_keys_separate(
    tmp_path,
):
    config = resource_config(tmp_path)
    screen = TerminalScreen(io.StringIO())
    screen.feed(b"parent terminal evidence")
    with Shutdown() as shutdown, local_mcp(tmp_path, shutdown) as external:
        resources = resources_for(config, shutdown, external, screen)
        server_id = identify_process(external, external, "parent")
        assert int(server_id.text) > 0
        with _create_model_client(
            config,
            provider=config.provider,
            model=None,
            prompt_cache_key=None,
            owner=None,
            recorder=None,
        ) as model:
            output_paths = []
            for name in ("first", "second"):
                directory = tmp_path / name
                directory.mkdir()
                child_owner = ResourceOwner()
                try:
                    tools = resources.tools(
                        model,
                        directory,
                        "workspace",
                        owner=child_owner,
                        cancel=Cancellation(),
                    )
                    names = {item["name"] for item in tools.responses_tools()}
                    assert {"fs", "run", "mcp_call", "mcp_status"} <= names
                    assert (
                        identify_process(tools, external, "child") == server_id
                    )
                    screen_result = run_tool(
                        tools, "read_screen", call_arguments("screen")
                    )
                    assert "parent terminal evidence" in screen_result.text
                    result = run_tool(
                        tools,
                        "fs",
                        call_arguments(
                            "read",
                            ops=[
                                {
                                    "key": "same-read-key",
                                    "op": "read",
                                    "path": str(tmp_path / "prompt.md"),
                                }
                            ],
                        ),
                    )
                    assert "Shared system instructions." in result.text
                    assert "duplicate key" not in result.text
                    command = [
                        sys.executable,
                        "-c",
                        f"import os; os.write(1, {name.encode()!r})",
                    ]
                    run_tool(
                        tools,
                        "run",
                        call_arguments("same-alias", command=command),
                    )
                    lookup = run_tool(
                        tools,
                        "read_command_output",
                        call_arguments("lookup", alias="same-alias"),
                    )
                    result = json.loads(lookup.text)
                    output_path = directory / "command_outputs"
                    assert result["output_path"].startswith(str(output_path))
                    files = list(output_path.glob("*.log"))
                    assert any(
                        file.read_bytes() == name.encode() for file in files
                    )
                    output_paths.append(result["output_path"])
                finally:
                    child_owner.close()
                assert (
                    identify_process(external, external, "after-child")
                    == server_id
                )
            assert output_paths[0] != output_paths[1]


def test_read_only_resources_do_not_offer_borrowed_external_tools(tmp_path):
    config = resource_config(tmp_path)
    with Shutdown() as shutdown, local_mcp(tmp_path, shutdown) as external:
        resources = resources_for(config, shutdown, external)
        directory = tmp_path / "read-only"
        directory.mkdir()
        with _create_model_client(
            config,
            provider=config.provider,
            model=None,
            prompt_cache_key=None,
            owner=None,
            recorder=None,
        ) as model:
            child_owner = ResourceOwner()
            try:
                tools = resources.tools(
                    model,
                    directory,
                    "read_only",
                    owner=child_owner,
                    cancel=Cancellation(),
                )
                names = {item["name"] for item in tools.responses_tools()}
                assert "mcp_call" not in names
                assert "mcp_status" not in names
            finally:
                child_owner.close()
        result = identify_process(external, external, "still-running")
        assert int(result.text) > 0


def test_failed_and_disabled_mcp_leave_child_builtins_usable(tmp_path):
    config = resource_config(tmp_path)
    with Shutdown() as shutdown:
        external = mcp_service(
            {
                "disabled": {
                    "type": "local",
                    "enabled": False,
                    "timeout_seconds": 1,
                    "command": [str(tmp_path / "must-not-start")],
                },
                "failed": {
                    "type": "local",
                    "enabled": True,
                    "timeout_seconds": 1,
                    "command": [str(tmp_path / "missing-server")],
                },
            },
            tmp_path,
            McpAuthStore(tmp_path / "auth.json"),
            shutdown=shutdown,
            shutdown_timeout_seconds=1,
            oauth_config=config.mcp.oauth.as_dict(),
        )
        try:
            external.wait_until_ready(2)
            resources = resources_for(config, shutdown, external)
            directory = tmp_path / "child"
            directory.mkdir()
            with _create_model_client(
                config,
                provider=config.provider,
                model=None,
                prompt_cache_key=None,
                owner=None,
                recorder=None,
            ) as model:
                child_owner = ResourceOwner()
                try:
                    tools = resources.tools(
                        model,
                        directory,
                        "workspace",
                        owner=child_owner,
                        cancel=Cancellation(),
                    )
                    names = {item["name"] for item in tools.responses_tools()}
                    assert {"fs", "run", "mcp_status"} <= names
                    result = run_tool(
                        tools, "mcp_status", call_arguments("status")
                    )
                    status = json.loads(result.text)
                    assert {
                        item["name"]: item["status"]
                        for item in status["servers"]
                    } == {"disabled": "disabled", "failed": "failed"}
                finally:
                    child_owner.close()
        finally:
            external.close()


class StartupGate:
    def __init__(self, external):
        self._external = external

    def wait_until_ready(self, timeout):
        message = "child startup must not wait for MCP discovery"
        raise AssertionError(message)

    def snapshot(self):
        return self._external.snapshot()


@pytest.mark.parametrize("cancel_startup", [False, True])
def test_child_borrows_immediately_or_cancels_without_closing_parent_services(
    tmp_path, cancel_startup
):
    config = resource_config(tmp_path)
    with Shutdown() as shutdown, local_mcp(tmp_path, shutdown) as external:
        gate = StartupGate(external)
        resources = resources_for(config, shutdown, gate)
        directory = tmp_path / "child"
        directory.mkdir()
        cancel = Cancellation()
        if cancel_startup:
            cancel.cancel()
        with _create_model_client(
            config,
            provider=config.provider,
            model=None,
            prompt_cache_key=None,
            owner=None,
            recorder=None,
        ) as model:

            def open_tools():
                child_owner = ResourceOwner()
                try:
                    tools = resources.tools(
                        model,
                        directory,
                        "workspace",
                        owner=child_owner,
                        cancel=cancel,
                    )
                    return identify_process(tools, external, "child")
                finally:
                    child_owner.close()

            if cancel_startup:
                with pytest.raises(RequestCancelled):
                    open_tools()
            else:
                assert int(open_tools().text) > 0
        result = identify_process(external, external, "parent-survives")
        assert int(result.text) > 0
